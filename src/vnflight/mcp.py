"""Simple MCP server for vnflight.

Exposes game tools (wait, act, screenshot, state, etc.) via the
Model Context Protocol, for a user or LLM playing a visual novel
through any MCP client.

Usage:
    vnflight mcp [--bridge URL] [--game GAME_ID] [--slot SLOT]
    python -m vnflight.mcp [--bridge URL] [--game GAME_ID] [--slot SLOT]
"""

from __future__ import annotations

import argparse
import contextvars
import copy
import inspect
import json
import os
import re
import secrets
import subprocess
import sys
import time
from typing import Any


def normalize_tool_arguments(arguments):
    """Drop private fields after the MCP SDK validates the public schema.

    Do not coerce booleans or discard nulls here: the SDK refuses those before
    dispatch, and direct callers must not turn malformed identities into work.
    """
    if not isinstance(arguments, dict):
        raise ValueError("Tool arguments must be an object")
    return {key: value for key, value in arguments.items() if not key.startswith("_")}


from .credentials import reject_token_arguments, CredentialError, CredentialRole, record_install_claim, record_is_settled
from .session_runtime import (open_session, create_private_runtime, stop_reservation, StopIncomplete,
                              stop_incomplete_result)
from .process_ownership import terminate_owned_process
from . import __version__
from .client import BridgeClient, normalize_bridge_url
from .format import ANOMALY_VISIBILITY_MODES, set_text_interface
from .result_json import (RESULT_FORMATS, debug_wait_result, friendly_json_result, handler_format, recorded_ended_by,
                          recorded_game_status, recorded_status_line)
from .tool_text import OUTPUT_FORMAT_CONTRACT, answering_tool, render_tool_text
from .render_text import display_number
from .client import _is_dynamic_slot_selector
from .handlers import (
    HandlerContext,
    _story_window,
    Hooks,
    handle_stop,
    handle_tool,
    launch_timeout_limit,
    run_presentation_transition,
    strip_internal_result_fields,
)


# The hard maximum of one tool call (VNFLIGHT_CALL_SECONDS, default 5
# minutes). The MCP host must allow at least this long per tool call (for
# Claude Code, MCP_TOOL_TIMEOUT).
from .act_settle import CALL_BUDGET_SECONDS
_MCP_TOOL_RESPONSE_BUDGET_S = CALL_BUDGET_SECONDS
_MCP_TOOL_MUTATION_BUDGET_S = CALL_BUDGET_SECONDS - 5.0
_MORE_MOTION_SAMPLES = 'More motion samples remain for a later reply.'


_TRANSPORT_BOUNDED_TOOLS = {
    "wait", "act", "adjust", "drag", "input_text", "back", "back_all", "auto_skip", "save",
    "load", "saves", "advance", "rewind", "replay", "command",
    "launch", "stop", "set_profile",
}


# Tools that act on a running game.  Without a bound slot they used to run
# anyway and answer state_unavailable / (no new events) for the whole
# budget; a user who followed "mcp --game X" (which only connects) saw 100 s
# of nothing.  They are refused up front with the way out instead.
_TOOLS_NEEDING_A_GAME = {
    "wait", "act", "adjust", "drag", "input_text", "state", "sections", "info", "transcript", "screenshot",
    "back", "back_all", "advance", "rewind", "replay", "save", "saves", "load",
    "auto_skip", "set_profile", "inspect", "progress", "command", "recover_transport",
}


def _cancelled_recovery_observation(name, arguments, *, uncertain_commands=(),
                                    uncertain_actions=(), pending_load=None):
    """These calls cannot submit a fresh gameplay mutation."""
    from .client import _load_redelivery
    from .handlers import _coerce_bool
    return (name in {"state", "sections", "info", "transcript", "saves", "progress",
                     "inspect", "set_format", "screenshot", "games", "save_scan"}
            # A public, unscoped wait releases a rewind hold.
            or (name == "wait" and isinstance(arguments.get("action_nonce"), str)
                and bool(arguments["action_nonce"].strip())
                # A missing receipt can trigger redelivery of a lost POST.
                and arguments["action_nonce"] not in uncertain_actions)
            # auto_skip without enabled only reads the setting.
            or (name == "auto_skip" and arguments.get("enabled") is None)
            # Without retry it only reads the receipt-delivery status; the
            # handler's own reading of retry decides.
            or (name == "recover_transport" and not _coerce_bool(arguments.get("retry")))
            or (name == "command" and isinstance(arguments.get("command_nonce"), str)
                and bool(arguments["command_nonce"].strip())
                and arguments.get("name") != "act"
                # A retained lost POST can be resubmitted after the bridge
                # proves it never arrived. That needs a fresh state read too.
                and arguments["command_nonce"] not in uncertain_commands
                # A pending load outlives the bounded generic command cache.
                and not (arguments.get("name") == "load" and pending_load
                         and arguments["command_nonce"] == pending_load.get("nonce")
                         and _load_redelivery(pending_load) is not None)))


def _cancelled_public_result(result):
    """An interrupted response is a historical receipt, not a current surface."""
    if not isinstance(result, dict):
        return result
    result = dict(result, surface_current=False)
    for key in ("controls", "input_controls"):
        if result.get(key) == []:
            result.pop(key)
    if isinstance(result.get("wait"), dict):
        result["wait"] = _cancelled_public_result(result["wait"])
    return result


def unbound_game_error(
    tool: str, game_hint: str | None, active_tool_names,
) -> dict:
    """The refusal a game-bound tool returns when no game is running."""
    from .lib import cli_command_hint
    game = game_hint or "<game>"
    cli = cli_command_hint()
    if "launch" in set(active_tool_names or ()):
        # A CLI launch would start the game on another bridge and session,
        # which this server cannot see; only its own launch tool binds here.
        way_out = f"Call launch(game_id=\"{game}\") first."
    else:
        way_out = (
            f"Ask the operator to run `{cli} launch {game}`, delegate its session, "
            "and restart this server with that session file; or "
            "start the server with --capabilities lifecycle (or all) and "
            f"call launch(game_id=\"{game}\")."
        )
    from .action_outcome import refusal
    return refusal(
        "no_game_bound",
        f"No running game is bound to this MCP server"
        f"{' for ' + repr(game_hint) if game_hint else ''}. "
        "`mcp --game` connects to a running game; it does not launch "
        "one. " + way_out,
        tool=tool, game=game_hint)


def switch_bridge_credential(client, new_url, session_file, *, release=None):
    runtime = open_session(bridge_url=new_url, session_file=session_file, principal="agent")
    credential = (runtime.client().credential if runtime.document["active_reservation"] is not None
                  else runtime.credentials.launcher)
    if credential.binding.bridge_url != runtime.binding.bridge_url:
        raise CredentialError("Credential does not match bridge URL")
    if release is not None and not release(runtime.binding):
        raise ValueError("Could not retire the previous private bridge. No switch was made.")
    client.reset_binding()
    client.bridge_url = runtime.binding.bridge_url
    client.bind_credential(credential)
    client.session_runtime = runtime
    return runtime


def stop_owned_games(ctx, timeout=12.0):
    if ctx is None:
        return {"ok": False, "error": "Owned session context unavailable"}
    runtime = getattr(ctx.client, "session_runtime", None)
    if runtime is None:
        return {"ok": False, "error": "Owned session unavailable"}
    results = []
    for identity, record in list(runtime.refresh()["reservations"].items()):
        # Shutdown stops what may still run or hold an installation; a stale
        # handshake file alone needs no stop (the launch path removes it).
        if record_is_settled(record) and not record_install_claim(record):
            continue
        try:
            warnings = []
            stop_reservation(runtime, identity, warnings=warnings, retained_raises=True)
            # A retained cleanup record means the game may still run; this
            # shutdown is not clean.
            retained = bool((runtime.refresh()["reservations"].get(identity) or {}).get("cleanup_pending"))
            results.append({"ok": not retained, **({"cleanup_unconfirmed": True} if retained else {}),
                            **({'warnings': warnings} if warnings else {})})
        except StopIncomplete as exc:
            results.append(stop_incomplete_result(exc, game_launch_id=identity,
                                                  **({'warnings': warnings} if warnings else {})))
        except Exception as exc:
            results.append({"ok": False, "error": str(exc)})
    return results


def stamp_act_invocation(
    arguments: dict, server_instance_id: str,
) -> dict:
    """Attach diagnostic-only provenance to one MCP act invocation."""
    stamped = dict(arguments)
    stamped["_mcp_server_instance_id"] = server_instance_id
    stamped["_mcp_call_id"] = secrets.token_hex(16)
    stamped["_mcp_original_target"] = arguments.get("target")
    return stamped


def apply_private_launch_policy(
    name: str, arguments: dict, *, shared_bridge: bool,
) -> dict:
    """Require owned launch replacement independent of current attachment."""
    if name != "launch" or shared_bridge:
        return arguments
    prepared = dict(arguments)
    prepared["_stop_existing"] = True
    return prepared


def _mcp_result_text(
    name: str,
    arguments: dict,
    result: object,
    default_format: str,
) -> str:
    """Render text output before private chronology metadata is stripped.

    ``arguments`` are the call's own, which resume guidance repeats.
    """
    from .action_outcome import finalize_action_result
    result = finalize_action_result(result)
    fmt = arguments.get("format") or default_format
    name = answering_tool(name, result)
    # Every tool reads as text in text/quiet format (one wording set with the
    # CLI); navigation tools return the screen they lead to, like act does.
    # As JSON that is the whole raw bridge state (a Roadwarden map back was
    # ~70k characters); as text it is the presented decision (~2k).
    note = None
    if fmt in ("text", "quiet") and isinstance(result, dict):
        try:
            return render_tool_text(name, result, arguments).encode(
                "utf-8", "backslashreplace").decode("utf-8")
        except Exception as exc:
            # An adapter-shaped value the text renderer cannot read must not
            # fail a call the JSON envelope answers; that envelope follows.
            note = "Text rendering failed ({}); the result follows as JSON.".format(type(exc).__name__)
    public = strip_internal_result_fields(result) if isinstance(
        result, dict) else result
    if fmt == "json":
        # Friendly JSON; "debug" (and an unknown value) keeps the envelope.
        public = friendly_json_result(name, public, ended_by=recorded_ended_by(result),
                                      status_line=recorded_status_line(result),
                                      game_status=recorded_game_status(result))
    elif fmt == "debug" and name == "wait":
        public = debug_wait_result(public, result)
    # Filesystem names can contain unpaired UTF-16 surrogates. Keep JSON
    # reversible without passing invalid Unicode into MCP's UTF-8 serializer.
    text = json.dumps(public, ensure_ascii=False, indent=2)
    if note is not None:
        text = note + "\n" + text
    return text.encode("utf-8", "backslashreplace").decode("utf-8")

# ---------------------------------------------------------------------------
# Tool definitions (MCP schema)
# ---------------------------------------------------------------------------

# One wording for every per-call format argument.
_FORMAT_ARGUMENT_DESCRIPTION = (
    "Output format: text (default), quiet (minimal), json (structured, without "
    "bookkeeping), debug (the full JSON envelope)")

# act and adjust share one lifecycle default; drag waits only for its receipt.
_ACTION_TIMEOUT_DESCRIPTION = (
    "Action lifecycle seconds (up to 240 seconds, within the call budget)")

CAPABILITY_DEFAULT = "play"
CAPABILITIES = {"play", "lifecycle", "diagnostic", "admin"}
DEBUG_CAPABILITIES = {"diagnostic", "admin"}

_TOOLS = [
    {
        "name": "wait",
        "capability": "play",
        "description": (
            "Watch the story unfold until a decision point (choice or text input). "
            "Returns dialogue, narration, and any pending choice. "
            "Returns on a decision, an ending, a held line, 20 s without new story or 240 s total. "
            "On a held line use advance(). "
            "JSON responses include a controls table with the numbers actually returned. "
            "input_controls lists keys, bars and drags; use numbered controls' operations: act for keys/buttons, adjust for supported sliders, drag(source,target) for supported drag pairs. "
            "A panel may cover the story menu. Close it using its displayed controls, "
            "then read state() before choosing from that menu."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "timeout": {
                    "type": "number",
                    "minimum": 0,
                    "description": "Maximum wait in seconds. Use a smaller timeout to read a long scene in shorter pieces.",
                },
                "format": {
                    "type": "string",
                    "enum": list(RESULT_FORMATS),
                    "description": _FORMAT_ARGUMENT_DESCRIPTION,
                },
                "action_nonce": {
                    "type": "string",
                    "description": (
                        "Recover and drain one interrupted act transaction. "
                        "Normally omitted; plain wait selects this client's "
                        "oldest undrained action automatically."
                    ),
                },
            },
        },
    },
    {
        "name": "act",
        "capability": "play",
        "description": (
            # Fresh agents guessed label= / action= on their first call
            # (3 of 12), so the very first thing this says is the call
            # shape with the argument named.
            "Call as act(target=\"3\") - the one required argument is "
            "`target`: a number from the last rendered choice list (1-based, "
            "as a string), or the text of a choice or screen button "
            "(e.g. act(target=\"Leave the comms room\")). "
            "Numbers refer to the menu you last read; to make several choices "
            "in one turn (batched calls), use labels. "
            "In JSON, use controls[].number; raw indices and unnumbered buttons are not numeric targets. "
            "Exact labels take priority over prefixes; duplicate labels require a displayed number. "
            "A digit that is also another control's label is ambiguous; pass by=\"number\" or "
            "by=\"label\" to say which you mean. "
            "By default, the tool waits for "
            "the next decision, up to 240 s total. Each new story line restarts a 20 s idle timer. "
            "If an accepted action is still settling, "
            "continue it with wait(action_nonce=...) using the returned nonce. "
            "A panel may cover the story menu. Close it using its displayed controls, "
            "then read state() before choosing from that menu."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "target": {
                    "type": ["string", "integer"],
                    "description": "Choice number (1-based), choice label, or button name",
                },
                "by": {
                    "type": "string",
                    "enum": ["auto", "number", "label"],
                    "default": "auto",
                    "description": (
                        "How to read target: \"number\" = displayed number only, \"label\" = "
                        "label only (never a number or id), \"auto\" = either. Use number or "
                        "label when a control's label is itself a number."
                    ),
                },
                "wait": {
                    "type": "boolean",
                    "description": "Wait for story events after acting (default true)",
                },
                "action_nonce": {
                    "type": "string",
                    "description": (
                        "Stable client identity for retrying the same logical "
                        "action. Normally generated automatically."
                    ),
                },
                "accept_timeout": {
                    "type": "number",
                    "description": "Seconds to wait for bridge acceptance (default 15)",
                    "default": 15,
                },
                "result_timeout": {
                    "type": "number",
                    "description": (
                        "Action-lifecycle seconds covering preflight, bridge "
                        "acceptance, and settlement. Required stream-"
                        "presentation drain time is excluded. Total tool wall "
                        "time may be longer. The lifecycle budget is capped "
                        "by the remaining MCP transport/mutation "
                        "budget. A smaller value also hands flowing story "
                        "back sooner (about this many seconds minus 5, at "
                        "least 20), so you can read long scenes as they play."
                    ),
                },
            },
            "required": ["target"],
        },
    },
    {
        "name": "drag",
        "capability": "play",
        "description": (
            "Drag a displayed drag_source onto a displayed drop_target from the same state. "
            "Use shared numbers, unique exact labels or numbered row IDs (controls[].id). Discovery IDs and control_id are not selectors. No coordinate addressing. "
            "A completed gesture reports native observations, not game acceptance; target/readback may be unavailable and callback observations may be truncated. "
            "Partial movement can remain after cancellation. A wait timeout does not cancel the gesture or prove no effect. Continue with wait(action_nonce=...) using the original nonce; do not submit a new drag."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "source": {"type": ["string", "integer"], "description": "Displayed drag source"},
                "target": {"type": ["string", "integer"], "description": "Displayed drop target from the same state"},
                "by": {
                    "type": "string",
                    "enum": ["auto", "number", "label"],
                    "default": "auto",
                    "description": (
                        "How to read source and target: \"number\" = displayed number only, \"label\" = "
                        "label only (never a number or id), \"auto\" = either. Use number or "
                        "label when a control's label is itself a number."
                    ),
                },
                "wait": {"type": "boolean", "default": True},
                "action_nonce": {"type": "string", "description": "Stable identity of this exact endpoint pair"},
                "accept_timeout": {"type": "number", "default": 15},
                "result_timeout": {"type": "number", "description": "Action lifecycle seconds (default 60)"},
            },
            "required": ["source", "target"],
        },
    },
    {
        "name": "adjust",
        "capability": "play",
        "description": (
            "Call adjust(target=\"3\", value=60) for a numbered slider advertising operations=['adjust']. "
            "value is an adjustment position in its displayed range, not necessarily the game's stored value. "
            "Integer-range sliders require whole numbers. The game may clamp, round, or transform the value. "
            "The receipt distinguishes requested/applied positions and rebuilt observed value. "
            "Protected and unsupported sliders refuse without mutation. Continue an unsettled operation with "
            "wait(action_nonce=...) rather than submitting it again."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "target": {"type": ["string", "integer"], "description": "Displayed slider number, label, or numbered row ID"},
                "by": {
                    "type": "string",
                    "enum": ["auto", "number", "label"],
                    "default": "auto",
                    "description": "Read target as a displayed number only, a label only, or either",
                },
                "value": {"type": "number", "description": "Finite adjustment position"},
                "wait": {"type": "boolean", "default": True},
                "action_nonce": {"type": "string", "description": "Stable identity for retrying the same adjustment"},
                "accept_timeout": {"type": "number", "default": 15},
                "result_timeout": {"type": "number", "description": _ACTION_TIMEOUT_DESCRIPTION},
            },
            "required": ["target", "value"],
        },
    },
    {
        "name": "input_text",
        "capability": "play",
        "description": (
            "Type text when the game asks for input (e.g. character name). "
            "By default, confirms the native input result, then reads the next story events. "
            "HTTP acceptance alone is not success. If input_pending is true, retry identical "
            "text with the returned request_id; do not submit it to a different prompt."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "The text to enter",
                },
                "wait": {
                    "type": "boolean",
                    "description": "Wait for native confirmation and story events (default true). False returns pending until confirmed.",
                },
                "request_id": {
                    "type": "string",
                    "description": (
                        "Retry only: reuse the request_id from a pending or "
                        "acceptance-unknown input result with identical text. "
                        "Cancelled or superseded input requires reading the current state."
                    ),
                },
                "timeout": {
                    "type": "number",
                    "minimum": 0,
                    "description": "Seconds for native confirmation and the following story together, up to 240 s. Story returns after 20 s of silence.",
                },
            },
            "required": ["text"],
        },
    },
    {
        "name": "screenshot",
        "capability": "play",
        "description": "Capture the screen with visible controls marked. Set marks=false for a clean image.",
        "parameters": {"type": "object", "properties": {"marks": {"type": "boolean", "default": True}}},
    },
    {
        "name": "state",
        "capability": "play",
        "description": (
            "The current screen and its choices: screen text, the choice menu, buttons and "
            "controls, and the game's one-line status. Stats and inventory are read with info(). "
            "JSON includes controls with number, label, source and an id when available. "
            "input_controls lists keys, bars and drags; use numbered controls' operations: act for keys/buttons, adjust for supported sliders, drag(source,target) for supported drag pairs. "
            "A panel may cover the story menu. Close it using its displayed controls, "
            "then read state() before choosing from that menu."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "format": {
                    "type": "string",
                    "enum": list(RESULT_FORMATS),
                    "description": _FORMAT_ARGUMENT_DESCRIPTION,
                },
            },
        },
    },
    {
        "name": "info",
        "capability": "play",
        "description": (
            "Read-only game information the game shows outside the current screen: status, "
            "stats, inventory and any blocks the game's adapter adds. info() lists every block "
            "(large ones folded to a summary line); info(node=\"STATS\") or "
            "info(node=\"STATS/Skills\") returns one block in full, named as its header reads. "
            "Clicks nothing."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "node": {
                    "type": "string",
                    "description": "The block to show in full, as its header reads (e.g. STATS, STATS/Skills)",
                },
                "format": {
                    "type": "string",
                    "enum": list(RESULT_FORMATS),
                    "description": _FORMAT_ARGUMENT_DESCRIPTION,
                },
            },
        },
    },
    {
        "name": "sections",
        "capability": "play",
        "description": (
            "Replies (act, wait, state, load, ...) may fold a long section into a '--- NAME (closed) ---' "
            "header with an item count. sections(show=\"NAME\") lists its rows and their numbers "
            "without clicking anything; open and close set which sections later replies fold "
            "(open also lists the rows)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "show": {
                    "type": ["string", "array"],
                    "items": {"type": "string"},
                    "description": "Section name(s) whose rows to list now",
                },
                "open": {
                    "type": ["string", "array"],
                    "items": {"type": "string"},
                    "description": "Section name(s) replies show in full from now on",
                },
                "close": {
                    "type": ["string", "array"],
                    "items": {"type": "string"},
                    "description": "Section name(s) replies fold from now on",
                },
                "format": {
                    "type": "string",
                    "enum": list(RESULT_FORMATS),
                    "description": _FORMAT_ARGUMENT_DESCRIPTION,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "transcript",
        "capability": "play",
        "description": (
            "Review rendered dialogue and events. Results include opaque "
            "first_cursor/last_cursor values for stable history paging."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "last": {
                    "type": "integer",
                    "description": "Number of rendered events (default 20)",
                    "default": 20,
                    "minimum": 1,
                },
                "before": {
                    "type": "string",
                    "description": (
                        "Return events before an earlier first_cursor. "
                        "Mutually exclusive with after."
                    ),
                },
                "after": {
                    "type": "string",
                    "description": (
                        "Return events after an earlier last_cursor. "
                        "Mutually exclusive with before."
                    ),
                },
            },
        },
    },
    {
        "name": "back",
        "capability": "play",
        "description": (
            "Close the current overlay/menu/modal screen (sends Escape/Return). "
            "Does not move through dialogue history. Refuses on a custom "
            "`call screen` console it cannot safely dismiss for you (the "
            "error names the screen) -- act() on its visible Close/Release "
            "control, or use rewind() to roll back through it instead."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command_nonce": {
                    "type": "string",
                    "description": (
                        "Reuse only after an acceptance-unknown result for "
                        "this same tool and identical arguments."
                    ),
                },
            },
        },
    },
    {
        "name": "back_all",
        "capability": "play",
        "description": (
            "Close overlay/menu screens one after another until the world "
            "screen is back (bounded), then return the current state. Use "
            "it after you have read what you opened, e.g. an inventory item "
            "detail two menus deep. Reverses navigation only: it never picks "
            "a choice or runs a forward action, and it stops (with the "
            "shim's reason) on a custom called screen, a modal it cannot "
            "safely close, or a live choice."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "advance",
        "capability": "play",
        "description": (
            "Advance one dialogue interaction, like pressing Space/click once. "
            "On a held line this also reads what follows up to the next stop. "
            "Does not enable auto-forward and should not be used to pick choices."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command_nonce": {
                    "type": "string",
                    "description": (
                        "Reuse only after an acceptance-unknown result for "
                        "this same tool and identical arguments."
                    ),
                },
            },
        },
    },
    {
        "name": "rewind",
        "capability": "play",
        "description": (
            "Move one normal dialogue/checkpoint backward using Ren'Py rollback "
            "(usually one line), or with to=\"choice\" back to the last choice you made "
            "(count=n: n choices back), to undo it. It steps back from the game's real position and "
            "the reply shows where it landed. This also rolls "
            "back through a custom `call screen` console back() cannot safely "
            "close for you; use back() instead only for plain registered "
            "overlays/menus, which it dismisses without touching story history. "
            "Honours the game's rollback restrictions. The landing is held "
            "(auto-advance, auto-forward and single-choice auto-skip pause) so you can "
            "rewind again; wait() or an act() that moves the story on resumes them. The configured "
            "auto-advance setting itself is unchanged."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "to": {
                    "type": "string",
                    "enum": ["choice"],
                    "description": "\"choice\": rewind to the last choice you made.",
                },
                "count": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "With to=\"choice\": how many choices back (default 1).",
                },
                "command_nonce": {
                    "type": "string",
                    "description": (
                        "Reuse only after an acceptance-unknown result for "
                        "this same tool and identical arguments."
                    ),
                },
            },
        },
    },
    {
        "name": "replay",
        "capability": "play",
        "description": (
            "Roll forward after rewind/backward dialogue navigation. "
            "Only works when Ren'Py has roll-forward history available."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command_nonce": {
                    "type": "string",
                    "description": (
                        "Reuse only after an acceptance-unknown result for "
                        "this same tool and identical arguments."
                    ),
                },
            },
        },
    },
    {
        "name": "saves",
        "capability": "play",
        "description": "List save slots and display names in the current game's save namespace. Read-only; pass the returned physical slot to load.",
        "parameters": {
            "type": "object",
            "properties": {
                "offset": {"type": "integer", "minimum": 0, "default": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 50},
            },
        },
    },
    {
        "name": "save",
        "capability": "play",
        "description": ("Save the game. With no slot and no name it is the game's quick save (quick-1; older "
                        "quick saves move down, as with the game's Quick Save); other existing saves are "
                        "preserved unless overwrite is explicitly true."),
        "parameters": {
            "type": "object",
            "properties": {
                "slot": {
                    "type": ["string", "integer"],
                    "description": (
                        "Save slot/alias. Omit with no name for the game's quick save slot; "
                        "omit with name to derive a distinct named slot."
                    ),
                },
                "name": {
                    "type": "string",
                    "description": (
                        "Display name for the save. If slot is omitted, "
                        "also used to derive the save slot alias."
                    ),
                },
                "overwrite": {
                    "type": "boolean",
                    "description": "Explicitly replace an existing save in the selected slot; false by default.",
                    "default": False,
                },
                "other": {
                    "type": "boolean",
                    "description": ("Allow replacing a save that is not yours (the player's or another "
                                    "vnflight slot's), with overwrite or by a quick save; false by default."),
                    "default": False,
                },
                "command_nonce": {
                    "type": "string",
                    "description": (
                        "Reuse only after an acceptance-unknown result for "
                        "this same tool and identical arguments."
                    ),
                },
            },
        },
    },
    {
        "name": "load",
        "capability": "play",
        "description": "Load using the physical slot returned by save, or name used with save(name=...). Pass only one. Omit both for the newest quick save, like the game's Quick Load.",
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "slot": {
                    "type": ["string", "integer"],
                    "description": "Physical slot returned by save. Cannot be combined with name. Omit both for the newest quick save.",
                },
                "name": {
                    "type": "string",
                    "description": "The name used with save(name=...). Cannot be combined with slot.",
                },
                "other": {
                    "type": "boolean",
                    "description": ("Load a save that is not yours (the player's or another vnflight "
                                    "slot's, as saves() lists them); false by default."),
                    "default": False,
                },
                "format": {
                    "type": "string",
                    "enum": list(RESULT_FORMATS),
                    "description": _FORMAT_ARGUMENT_DESCRIPTION,
                },
                "command_nonce": {
                    "type": "string",
                    "description": (
                        "Reuse only after an acceptance-unknown result for "
                        "this same tool and identical arguments."
                    ),
                },
            },
        },
    },
    # Lifecycle tools.
    {
        "name": "launch",
        "capability": "lifecycle",
        "description": (
            "Launch a visual novel game with the vnflight bridge. "
            "Starts the bridge server (if needed) and the game process. "
            "On this session's private bridge it first stops the game this "
            "session is playing (unsaved progress is lost; save first), and the "
            "new game starts with auto-advance on."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "game_id": {
                    "type": "string",
                    "description": "Game ID from vnflight config (e.g. 'mystic_cafe')",
                },
                "profile": {
                    "type": "string",
                    "description": "Timing profile to apply after launch (e.g. 'turbo')",
                },
                "timeout": {
                    "type": "integer",
                    "description": (
                        "Connection timeout in seconds. Omit to fit the remaining tool budget automatically. "
                        "Explicit values must leave room for startup and response overhead: at most about "
                        "{} seconds in this server's {}-second call budget, less the time stopping the "
                        "current game takes.".format(
                            display_number(launch_timeout_limit(_MCP_TOOL_MUTATION_BUDGET_S)),
                            display_number(CALL_BUDGET_SECONDS))),
                },
                "save_slot": {
                    "type": "string",
                    "description": ("Optional name for this playthrough's saves: an isolated save and persistent-data "
                                    "namespace, or for a Steam/GOG launch without an isolated_launch, "
                                    "the owner of its saves in the game's shared save folder."),
                },
                "debug": {
                    "type": "boolean",
                    "description": (
                        "Override the game's vnflight.json 'debug' setting for "
                        "this launch: shim command/action logging to the game's "
                        "debug_logs directory (bounded files reused across launches)."
                    ),
                },
            },
            "required": ["game_id"],
        },
    },
    {
        "name": "stop",
        "capability": "lifecycle",
        "description": "Stop a running game you launched (the bound game when none is named). The bridge refuses a game owned by another client.",
        "parameters": {
            "type": "object",
            "properties": {
                "game": {
                    "type": "string",
                    "description": "Game ID or slot to stop (omit to stop the bound slot)",
                },
                "format": {
                    "type": "string",
                    "enum": list(RESULT_FORMATS),
                    "description": _FORMAT_ARGUMENT_DESCRIPTION,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "games",
        "capability": "lifecycle",
        "description": "List all available visual novel games configured in vnflight.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "set_profile",
        "capability": "play",
        "description": "Apply a timing profile to the current game (e.g. 'turbo', 'default').",
        "parameters": {
            "type": "object",
            "properties": {
                "profile": {
                    "type": "string",
                    "description": "Profile name",
                },
                "command_nonce": {
                    "type": "string",
                    "description": (
                        "Reuse only after an acceptance-unknown result for "
                        "this same profile."
                    ),
                },
            },
            "required": ["profile"],
        },
    },
    {
        "name": "auto_skip",
        "capability": "play",
        "description": (
            "Toggle auto-skip for single-choice menus. When enabled (default), "
            "single-choice 'continue' prompts are resolved automatically. "
            "Disable when you need to interact with screen buttons (Travel, Map). "
            "Omit 'enabled' to query current state."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "enabled": {
                    "type": "boolean",
                    "description": "True to enable, False to disable. Omit to query.",
                },
                "command_nonce": {
                    "type": "string",
                    "description": (
                        "Reuse only after an acceptance-unknown result for "
                        "this same mode and identical arguments."
                    ),
                },
            },
        },
    },
    # Output format control.
    {
        "name": "set_format",
        "capability": "play",
        "description": (
            "Set the default output format for every tool's result, and how "
            "much engine diagnostics you see. format: 'text' (readable), "
            "'quiet' (text without nav/info), 'json' (structured: an action's "
            "action_outcome with any error, reason and guidance; the screen "
            "under the names wait and state use: story, pending, buttons, "
            "controls, input_controls, status (the screen's status line), "
            "stat_changes, game_status; an action's wait: {issued, "
            "ended_by, timed_out}, the wait tool's wait: {ended_by, "
            "timed_out}; nonces only while an action is unresolved), or "
            "'debug' (the full JSON envelope: nonces, fingerprints, the "
            "transaction and the raw nested wait). "
            "anomalies: 'errors' (default; report engine failures such as a "
            "Ren'Py exception screen), 'all' (also scrape diagnostics like "
            "duplicate buttons), or 'off'. story_window: seconds act() and "
            "wait() hold flowing story before handing it back (20 to 240). "
            "Smaller values split long scenes into shorter "
            "pieces. Pass any argument alone; with no arguments, read the "
            "current settings. " + OUTPUT_FORMAT_CONTRACT
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "format": {
                    "type": "string",
                    "enum": list(RESULT_FORMATS),
                    "description": "Output format",
                },
                "anomalies": {
                    "type": "string",
                    "enum": ["off", "errors", "all"],
                    "description": "Engine anomaly reporting level",
                },
                "story_window": {
                    "type": "number",
                    "description": "Seconds of flowing story per act()/wait() before it is handed back",
                },
            },
        },
    },
    # Bridge management (standalone MCP only).
    {
        "name": "bridge_connect",
        "capability": "lifecycle",
        "description": (
            "Connect within the provisioned session envelope or start a new private bridge. "
            "For an existing bridge, 'session_file' must match VNFLIGHT_SESSION_ENVELOPE "
            "provisioned by the operator ('url' may verify its address). It cannot select another session. Use 'start' to "
            "launch a new bridge on a free port. It refuses while a game is reserved; "
            "stop that game explicitly first. Games launched after "
            "this will connect to the new bridge."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "Bridge URL to connect to (e.g. http://127.0.0.1:8385)",
                },
                "start": {
                    "type": "boolean",
                    "description": "Start a new private bridge on a free port",
                },
                "session_file": {
                    "type": "string",
                    "description": "Path to a provisioned agent session bound to this bridge. Credentials from the previous bridge are never reused.",
                },
            },
            "dependentRequired": {"url": ["session_file"]},
        },
    },
]

# Diagnostic/admin tools — opt-in via --capabilities or legacy --debug.
_DEBUG_TOOLS = [
    {
        "name": "inspect",
        "capability": "diagnostic",
        "description": (
            "Debug: show captured game state, screen names, interactions, "
            "and pending request details."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "progress",
        "capability": "diagnostic",
        "description": (
            "Check game progress — story beats visited, key choices made, "
            "current phase, and endings reached. Requires a game-specific "
            "progress mod. WARNING: may contain spoilers."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "command",
        "capability": "admin",
        "description": "Send a raw game command (e.g. 'save', 'load', 'inspect'). Debug use only.",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Command name",
                },
                "args": {
                    "type": "object",
                    "description": "Command arguments",
                },
                "command_nonce": {
                    "type": "string",
                    "description": "Reuse the original nonce to recover this command's result. "
                                   "Keep the command name and arguments identical.",
                },
            },
            "required": ["name"],
        },
    },
    {
        "name": "recover_transport",
        "capability": "play",
        "description": "Inspect suspended shim receipt delivery. retry=true authorizes another bounded delivery attempt using the original occurrence; it never replays a game action.",
        "parameters": {"type": "object", "properties": {
            "retry": {"type": "boolean", "default": False},
        }},
    },
    {
        "name": "save_scan",
        "capability": "diagnostic",
        "description": (
            "Read-only diagnostic: scan Ren'Py .save files for likely vnflight/"
            "vnf_/llm shim references. Results are warnings, not proof of safety."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Ren'Py .save file or directory to scan",
                },
                "recursive": {
                    "type": "boolean",
                    "description": "Recurse into subdirectories when scanning a directory",
                    "default": False,
                },
            },
            "required": ["path"],
        },
    },
]


def parse_capabilities(value: str | None, *, debug: bool = False) -> set[str]:
    """Parse MCP tool capability names."""
    caps = {CAPABILITY_DEFAULT}
    if value:
        caps = {
            item.strip().lower()
            for item in value.split(",")
            if item.strip()
        }
    if "all" in caps:
        caps = set(CAPABILITIES)
    unknown = caps - CAPABILITIES
    if unknown:
        raise ValueError(f"Unknown MCP capabilities: {', '.join(sorted(unknown))}")
    if debug:
        caps |= DEBUG_CAPABILITIES
    return caps


def tools_for_capabilities(capabilities: set[str]) -> list[dict[str, Any]]:
    """Return MCP tool definitions exposed for the selected capabilities."""
    all_tools = _TOOLS + _DEBUG_TOOLS
    return [
        tool for tool in all_tools
        if tool.get("capability", CAPABILITY_DEFAULT) in capabilities
    ]


def parse_tool_allowlist(value: str | None) -> set[str] | None:
    """Parse an optional comma-separated MCP tool allowlist."""
    if not value:
        return None
    return {
        item.strip()
        for item in value.split(",")
        if item.strip()
    }


def select_tools(
    capabilities: set[str],
    tool_allowlist: str | None = None,
) -> list[dict[str, Any]]:
    """Return enabled tools after capability filtering and optional allowlist."""
    capability_tools = tools_for_capabilities(capabilities)
    requested = parse_tool_allowlist(tool_allowlist)
    if requested is None:
        return capability_tools

    all_tool_names = {tool["name"] for tool in _TOOLS + _DEBUG_TOOLS}
    unknown = requested - all_tool_names
    if unknown:
        raise ValueError(f"Unknown MCP tools: {', '.join(sorted(unknown))}")

    enabled_names = {tool["name"] for tool in capability_tools}
    disabled = requested - enabled_names
    if disabled:
        raise ValueError(
            "MCP tools not enabled by selected capabilities: "
            + ", ".join(sorted(disabled))
        )
    return [tool for tool in capability_tools if tool["name"] in requested]


def personalize_profile_tools(
    tools: list[dict[str, Any]],
    profiles: object,
) -> list[dict[str, Any]]:
    """Make profile-related MCP schemas reflect the loaded configuration.

    Capability and explicit allowlist filtering happen first.  This pass only
    describes functionality that is actually usable in the current process:
    without configured profiles ``set_profile`` is omitted and launch does not
    advertise a profile override.  A copied schema is returned so the module's
    static definitions remain reusable across MCP sessions and tests.
    """
    if isinstance(profiles, dict):
        names = sorted(
            str(name) for name, values in profiles.items()
            if isinstance(values, dict) and str(name) != "default"
        )
    else:
        names = []

    personalized = copy.deepcopy(tools)
    if not names:
        result = []
        for tool in personalized:
            if tool.get("name") == "set_profile":
                continue
            if tool.get("name") == "launch":
                properties = tool.get("parameters", {}).get("properties", {})
                properties.pop("profile", None)
            result.append(tool)
        return result

    choices = ["default", *names]
    display = ", ".join(choices)
    for tool in personalized:
        if tool.get("name") == "set_profile":
            tool["description"] = (
                "Apply a configured timing profile to the current game. "
                "'default' restores the built-in values of the settings profiles use, "
                "keeping launch policy and visual settings. "
                f"Available: {display}."
            )
            profile_schema = tool["parameters"]["properties"]["profile"]
            profile_schema["enum"] = choices
            profile_schema["description"] = (
                f"Configured profile name ({display})"
            )
        elif tool.get("name") == "launch":
            profile_schema = tool["parameters"]["properties"].get("profile")
            if profile_schema is not None:
                profile_schema["enum"] = choices
                profile_schema["description"] = (
                    f"Timing profile to apply after launch ({display})"
                )
    return personalized


def personalize_profile_tools_for_config(
    tools: list[dict[str, Any]],
    config: object,
    config_error: object = None,
) -> list[dict[str, Any]]:
    """Personalize profile schemas, preserving generic tools on read errors.

    A valid config with no profiles means profile operations are unavailable.
    An unreadable config is different: startup could not establish that fact,
    so retain the generic schema rather than silently removing tools for the
    lifetime of the MCP process.
    """
    if config_error:
        return copy.deepcopy(tools)
    profiles = config.get("profiles") if isinstance(config, dict) else {}
    return personalize_profile_tools(tools, profiles or {})


# ---------------------------------------------------------------------------
# MCP server (requires `mcp` package)
# ---------------------------------------------------------------------------

def mcp_server_info() -> dict:
    """Name and version the MCP server announces in serverInfo.

    The version is the package's __version__, not the mcp library's (which
    is what an unversioned Server() reports).
    """
    return {"name": "vnflight", "version": __version__}


def _find_free_port() -> int:
    """Find a free TCP port."""
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]



def run_server(
    bridge_url: str | None = None,
    game: str | None = None,
    slot: str | int | None = None,
    debug: bool = False,
    token: str | None = None,
    session_file: str | None = None,
    capabilities: str | None = None,
    tools: str | None = None,
    games_dir: str | None = None,
    observers: list | tuple | None = None,
) -> None:
    """Start a stdio MCP server.

    If bridge_url is None, starts a private bridge on a free port
    (cleaned up on normal exit). If bridge_url is provided, connects to
    an existing bridge using a provisioned agent session. CLI and standalone
    MCP default to private mode when neither bridge nor session is supplied.
    A hard process kill cannot run cleanup.

    ``observers`` lets an embedding program watch tool calls without
    changing them. Each observer may implement any of:

    - ``on_tool_result(name, arguments, result)``: called exactly once for
      every tool call that gets a reply (successes, refusals, argument
      errors, handler exceptions and cancellations alike), before the reply
      is sent. ``arguments`` omits private ``_``-prefixed fields; for
      ``input_text``, a string ``text`` is replaced by its length and every
      argument other than ``wait``, ``timeout``, ``request_id`` and
      ``format``, each with a valid value, by ``"[redacted]"``. ``result``
      is the structured result the agent's reply is rendered from (usually a dict;
      a masked ``input_text`` reply's ``value`` is redacted):
      a call that raises past the handler is ``{"error": ..., "_tool_error":
      True}``; a call the client cancels is ``{"cancelled": True, ...}``, and
      its late result, replayed on a later call, is not reported again (that
      later call is reported as not run). The MCP SDK's own input-schema
      refusal is reported as its reply's JSON dump, with the arguments as
      sent (for ``input_text``, a value-free validation error). Do not mutate either. It runs on the server's event loop, so it
      must return quickly (queue any slow I/O).
    - ``should_interrupt_wait()``: polled while ``wait`` (also act+wait)
      waits, per event batch and per idle tick; a truthy return ends the
      wait early with an interrupted result.
    - ``close()``: called once when the server shuts down.

    Observer exceptions, including from looking up these methods, are
    swallowed: an observer can never fail or change a tool call or the server.
    """
    if games_dir is not None:
        games_dir = os.path.abspath(os.path.expanduser(games_dir))
    try:
        import anyio
        from mcp.server import Server
        from mcp.server.stdio import stdio_server
        from mcp.types import CallToolResult, ImageContent, TextContent, Tool as MCPTool
        try:
            from mcp.types import CallToolRequest
        except ImportError:
            CallToolRequest = None
    except ImportError:
        Server = None
    if not hasattr(Server, "list_tools"):  # Absent, or a 2.x release.
        print("Error: MCP mode needs the 'mcp' package, version 1.x. Install it with: "
              'python -m pip install "mcp>=1.26,<2"', file=sys.stderr)
        sys.exit(1)

    import atexit
    set_text_interface("mcp")
    if token is not None:
        raise CredentialError("Raw MCP tokens are retired; use a provisioned --session-file")
    if "VNFLIGHT_TOKEN" in os.environ:
        raise CredentialError("VNFLIGHT_TOKEN is retired; use a provisioned session")
    if "VNFLIGHT_ADMIN_TOKEN" in os.environ:
        raise CredentialError("Agents cannot receive administrator credentials")
    try:
        active_capabilities = parse_capabilities(capabilities, debug=debug)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(2)
    try:
        active_tools = select_tools(active_capabilities, tools)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(2)
    owned_bridge = None
    owned_client = None
    owned_process_record = None
    session_file = session_file or os.environ.get("VNFLIGHT_SESSION_ENVELOPE")
    if bridge_url is None and session_file is None and any(
            name in os.environ for name in ("VNFLIGHT_LAUNCHER_TOKEN", "VNFLIGHT_SLOT_CAPABILITY")):
        raise CredentialError("Environment credentials require a bound --session-file; private startup cannot ignore them")
    if bridge_url is None and session_file is None:
        runtime, owned_client, owned_bridge, owned_process_record = create_private_runtime(_find_free_port())
    else:
        try:
            runtime = open_session(bridge_url=bridge_url, session_file=session_file, principal="agent")
        except FileNotFoundError:
            raise CredentialError("Session file not found: {}. Create one with `delegate <game> "
                                  "--out-session-file <path>` and check VNFLIGHT_SESSION_ENVELOPE.".format(
                                      session_file or os.environ.get("VNFLIGHT_SESSION_ENVELOPE"))) from None
    bridge_url = runtime.binding.bridge_url
    try:
        if slot is not None:
            client = runtime.client(selector=str(slot))
        elif runtime.document["active_reservation"] is not None:
            client = runtime.client(selector=game)
        else:
            client = BridgeClient(bridge_url, credential=runtime.credentials.launcher)
            client.session_runtime = runtime
        print("vnflight {} MCP server: {}".format(__version__, bridge_url), file=sys.stderr, flush=True)
        _owned_bridge_ref = [owned_bridge]
        _owned_process_ref = [owned_process_record]
        _owned_client_ref = [owned_client]
        # Separate client object: a later playable-client rebind cannot alter cleanup ownership.
        _ctx_ref = [None]
        if owned_bridge is not None:
            owner_play_client = BridgeClient(bridge_url, credential=runtime.credentials.launcher)
            owner_play_client.session_runtime = runtime
            _ctx_ref[0] = HandlerContext(client=owner_play_client, games_dir=games_dir)
    except BaseException:
        # Provisioning made an empty private bridge. If local client setup
        # fails before cleanup registration, release only that captured child.
        if owned_process_record is not None:
            if terminate_owned_process(owned_process_record):
                from .session_runtime import cleanup_private_runtime
                cleanup_private_runtime(runtime, owned_process_record)
        raise

    def _cleanup(*, stop_games=True):
        if _owned_process_ref[0] is None:
            return True
        if not stop_games:
            try:
                if _local_reservations(_ctx_ref[0].client):
                    return False
            except (OSError, ValueError):
                return False
        else:
            stopped = stop_owned_games(_ctx_ref[0])
            results = [stopped] if isinstance(stopped, dict) else stopped
            if any(not result.get("ok") for result in results):
                print("Owned game cleanup is incomplete; session and bridge retained.", file=sys.stderr, flush=True)
                return False
        inventory = _owned_client_ref[0].list_slots()
        if inventory is None:
            from .session_runtime import BridgeUnanswered, _probe_patiently
            try:
                status = _probe_patiently(_owned_client_ref[0].bridge_url)
            except BridgeUnanswered:
                status = None  # Private to this session, which has no game left on it.
            if status is None or status["bridge_launch_id"] != _owned_client_ref[0].credential.binding.bridge_launch_id:
                inventory = []  # Games were cleaned above; signal only the old owned process.
        if inventory is None or inventory:
            print("Owned bridge is not confirmed empty; retained.", file=sys.stderr, flush=True)
            return False
        if not terminate_owned_process(_owned_process_ref[0]):
            print("Owned bridge process identity is uncertain; retained.", file=sys.stderr, flush=True)
            return False
        try:
            from .session_runtime import cleanup_private_runtime
            if not cleanup_private_runtime(_ctx_ref[0].client.session_runtime, _owned_process_ref[0]):
                print("Private bridge storage retained: cleanup ownership could not be verified.", file=sys.stderr)
        except (OSError, ValueError) as exc:
            print("Private bridge storage cleanup deferred: " + str(exc), file=sys.stderr)
        _owned_process_ref[0] = None
        return True
    atexit.register(_cleanup)
    server_instance_id = secrets.token_hex(16)

    def _warn_mark_current_events_seen(error: str) -> None:
        print(
            f"Warning: mark_current_events_seen failed: {error}",
            file=sys.stderr,
            flush=True,
        )

    def _attach_to_running_slot() -> None:
        from .reader_continuation import attach_reader
        attach_reader(ctx, warn=_warn_mark_current_events_seen)

    def _rebind_after_bridge_connect():
        if client.credential is not None and client.credential.role == CredentialRole.SLOT:
            _attach_to_running_slot()

    def _after_command(cmd: str, result: dict) -> dict:
        return result

    ctx_hooks = Hooks(after_command=_after_command)

    ctx = HandlerContext(client=client, hooks=ctx_hooks, games_dir=games_dir)
    from .visual_history import VisualDelivery
    ctx.visual_delivery = VisualDelivery()
    client.on_binding_reset(ctx.visual_delivery.reset)
    from .reader_continuation import forget_reader_attachment
    client.on_binding_reset(lambda: forget_reader_attachment(ctx))

    if slot is not None:
        _attach_to_running_slot()
    elif not game:
        from .reader_continuation import attach_reader
        attach_reader(ctx, mark_new=False)

    if game:
        try:
            # Only attach when a slot for the game exists; with none the
            # attach used to print "mark_current_events_seen failed" at
            # every start of a connect-only server.
            if client.auto_select_slot(game_hint=game):
                _attach_to_running_slot()
        except Exception:
            pass  # Bridge may not be up yet — lazy connect on first tool call.

    def _ensure_attached():
        if client.slot_prefix:
            return
        selected_runtime = client.session_runtime
        selected_runtime.refresh()
        document = selected_runtime.document
        active = document["reservations"].get(document["active_reservation"]) or {}
        # A launch whose reservation is unconfirmed has no slot to play yet;
        # stop() or launch() resolves it, so it binds nothing here.
        if active.get("slot_id") is not None:
            client.bind_credential(selected_runtime.client().credential)
            _attach_to_running_slot()

    ctx.hooks.ensure_attached = _ensure_attached

    def _bridge_answers() -> bool:
        try:
            return bool(client.is_up())
        except Exception:
            return False
    try:
        from .lib import _load_config_with_error
        profile_config, profile_config_error = (
            _load_config_with_error(games_dir) if games_dir is not None
            else _load_config_with_error())
    except Exception as exc:
        profile_config, profile_config_error = None, str(exc)
    active_tools = personalize_profile_tools_for_config(
        active_tools, profile_config, profile_config_error,
    )
    active_tool_names = {tool["name"] for tool in active_tools}
    ctx.available_tools = frozenset(active_tool_names)

    observers = tuple(observers or ())
    def _observer_method(observer, method):
        # A raising property or __getattr__ counts as no method.
        try:
            found = getattr(observer, method, None)
        except Exception:
            return None
        return found if callable(found) else None

    # "is not None", never a truth test: a callable may be falsy or raise
    # from __bool__.
    _interrupt_checks = [check for check in (
        _observer_method(observer, "should_interrupt_wait") for observer in observers)
        if check is not None]
    if _interrupt_checks:
        # Without an interrupt check, wait() runs to its natural decision point.
        def _on_event_check_observers(_batch):
            for check in _interrupt_checks:
                try:
                    if check():
                        return True
                except Exception:
                    pass
            return None
        ctx.hooks.on_event = _on_event_check_observers

    def _close_observers():
        for observer in observers:
            close = _observer_method(observer, "close")
            if close is not None:
                try:
                    close()
                except Exception:
                    pass

    server = Server(**mcp_server_info())

    @server.list_tools()
    async def handle_list_tools() -> list[MCPTool]:
        return [
            MCPTool(
                name=t["name"],
                description=t["description"],
                inputSchema=t["parameters"],
            )
            for t in active_tools
        ]

    # Mutable state for connection management.
    # Shared bridge = user provided --bridge URL (not our private bridge).
    _shared_bridge = owned_bridge is None
    _state = {"game": game, "slot": slot, "owned_bridge": owned_bridge,
              "shared_bridge": _shared_bridge}
    from collections import deque
    from threading import Lock
    _cancelled_replies = deque()
    _cancelled_replies_lock = Lock()
    _cancelled_workers = set()
    # unreachable: the latest state read since the last cancellation found no
    # bridge answering. That may be one dropped reply, so it does not clear
    # the barrier; it only lets launch through, as stop and bridge_connect are.
    # recovered_epoch: a stop or reconnect replaced the binding while a
    # cancelled worker was still finishing; its end then owes no state read.
    _cancelled_observation = dict(epoch=0, required=False, unreachable=False, recovered_epoch=None)

    def _bound_game_ended():
        """One bounded read: has the bound game's reservation ended?"""
        if getattr(client, "_stream_closed_seen", False):
            return True
        from .presented_table import private_read
        try:
            # Observes nothing for the agent: launch may still be refused.
            with private_read(client):
                data = client.state(timeout=1.0)
        except Exception:
            return False
        return bool(getattr(client, "reservation_ended", False) or client.last_http_status == 410
                    or (isinstance(data, dict) and data.get("status") == "ended"))

    def cancelled_admission(name, arguments, *, probe=False):
        """probe: running in the call's worker, where a bridge read may block."""
        if name in {"stop", "bridge_connect"}:
            return None
        with _cancelled_replies_lock:
            pending = bool(_cancelled_workers or _cancelled_replies)
            needs_state = _cancelled_observation["required"]
            # With no game bound, or the bound game's reservation over, there
            # is no surface left to observe: launch may proceed, as after an
            # unreachable bridge.
            lifecycle_open = name == "launch" and (
                _cancelled_observation["unreachable"] or not client.slot_prefix
                or getattr(client, "reservation_ended", False))
        if name == "launch" and needs_state and not pending and not lifecycle_open:
            # The game may have quit since the last read. The worker's own
            # admission check reads it once; the event loop never blocks.
            if not probe:
                return None
            lifecycle_open = _bound_game_ended()
        if pending or (needs_state and not lifecycle_open and not _cancelled_recovery_observation(
                name, arguments, uncertain_commands=client._uncertain_command_submissions,
                uncertain_actions=client._uncertain_act_commands, pending_load=client._pending_load)):
            from .action_outcome import refusal
            message = ("A cancelled call interrupted observation. Read its recovered result, "
                       "then " + _cancelled_refresh_step() + " before sending a new action.")
            # Literal reasons, so the reason table's static checks see both.
            if pending:
                return refusal("cancelled_call_settling", requested_tool=name, requested_tool_was_run=False,
                               not_applied=True, retry_safe=True, message=message)
            return refusal("cancelled_state_refresh_required", requested_tool=name, requested_tool_was_run=False,
                           not_applied=True, retry_safe=True, message=message)
        return None

    def _stop_left_game_bound(result):
        """A game is still bound: the receipt names another, or its own end is unconfirmed."""
        bound = getattr(getattr(client.credential, "binding", None), "game_launch_id", None)
        stopped = result.get("game_launch_id")
        return bool(client.slot_prefix and bound
                    and (stopped != bound or result.get("cleanup_unconfirmed") is True))

    def _cancelled_refresh_step():
        """What clears the barrier with the tools this server offers."""
        if "state" in active_tool_names:
            return "call state()"
        # Without state, stopping the bound game clears it (launch is open
        # once no game is bound). Never advise leaving the configured bridge.
        if "stop" in active_tool_names:
            return "stop() the game"
        return "restart this MCP server (it offers neither state() nor stop())"

    def _local_reservations(peer):
        document = peer.session_runtime.refresh()
        return [row for row in document["reservations"].values()
                if not record_is_settled(row) or record_install_claim(row)]

    def _handle_bridge_connect(args):
        if args.get("token") is not None:
            from .action_outcome import refusal
            return refusal("invalid_argument", "Raw tokens are retired; provide session_file", _tool_error=True)
        try:
            session = args.get("session_file")
            if session and not args.get("start") and _owned_process_ref[0] is not None:
                # A validated reconnect to this exact private session is a
                # no-op. Keep its slot, reader and reservation intact.
                owned = _ctx_ref[0].client.session_runtime
                if os.path.abspath(session) == os.fspath(owned.path):
                    from .credentials import credential_bridge_url
                    from .session_runtime import _probe_or_none
                    # The ambient envelope is still the session at server
                    # startup. Validate the runtime we already own instead.
                    owned.refresh()
                    if args.get("url") and credential_bridge_url(args["url"]) != owned.binding.bridge_url:
                        raise ValueError("Bridge target conflicts with the selected session")
                    status = _probe_or_none(owned.binding.bridge_url)
                    if not status or status["bridge_launch_id"] != owned.binding.bridge_launch_id:
                        raise ValueError("The private bridge is unavailable or has changed.")
                    return {"ok": True, "bridge_url": owned.binding.bridge_url, "bridge_up": True,
                            "_binding_preserved": True}
            if args.get("start") or (session and _owned_process_ref[0] is not None):
                # Reconnecting is not authorization to stop a game. Inspect
                # before _cleanup, whose normal server-exit role includes stop.
                peers = []
                if _owned_process_ref[0] is not None:
                    peers.append(_owned_client_ref[0])
                if not any(peer.bridge_url == client.bridge_url for peer in peers):
                    peers.append(client)
                # Expired reservations can still have a slow-starting game
                # or a pending installation claim outside the live inventory.
                reservations = (_local_reservations(_ctx_ref[0].client)
                                if _owned_process_ref[0] is not None else [])
                for peer in peers:
                    if peer.credential is not None and peer.credential.role == CredentialRole.SLOT:
                        live = peer.state()
                        rows = None if peer.state_error else (
                            [] if live.get("reservation_ended") else [dict(
                                slot_id=peer.credential.binding.slot_id,
                                game_id=live.get("game_id") or live.get("game"),
                                status=live.get("status", "reserved"))])
                    elif peer.credential is not None and peer.credential.role == CredentialRole.LAUNCHER:
                        # Launcher credentials cannot enumerate other agents.
                        # Their provisioned session owns their reservations.
                        rows = _local_reservations(peer)
                    else:
                        rows = peer.list_slots()
                    if rows is None and peer is _owned_client_ref[0] and _owned_process_ref[0] is not None:
                        from .session_runtime import BridgeUnanswered, _probe_patiently
                        try:
                            status = _probe_patiently(peer.bridge_url)
                            gone = (status is None or status["bridge_launch_id"]
                                    != peer.credential.binding.bridge_launch_id)
                        except BridgeUnanswered:
                            gone = False  # Silent is not gone: refused below.
                        if gone:
                            # Our private bridge disappeared. Its session still
                            # owns any games it started: require explicit stop
                            # for those, but allow an empty session to recover.
                            # Never borrow inventory from a replacement bridge.
                            rows = _local_reservations(peer)
                    if rows is None:
                        from .action_outcome import refusal
                        return refusal("bridge_inventory_unavailable",
                                       str(getattr(peer, "state_error", None) or
                                           "Cannot verify that the current bridge is empty. It was retained."))
                    if peer is _owned_client_ref[0] and reservations:
                        # Local and live inventories can name the same slot.
                        # Prefer the live status, keeping any local-only claims.
                        live_slots = {row.get("slot_id") for row in rows}
                        reservations = [row for row in reservations
                                        if row.get("slot_id") not in live_slots]
                    reservations.extend(rows)
                if reservations:
                    from .action_outcome import refusal
                    return refusal("bridge_has_reservations",
                                   ("This bridge still has a reserved game. Use stop() explicitly before "
                                    + ("starting another bridge." if args.get("start") else "switching bridges.")),
                                   reservations=[{key: row.get(key) for key in
                                                  ("slot_id", "game_id", "status")}
                                                 for row in reservations])
            if args.get("start"):
                # Start the replacement before retiring the current bridge: a
                # failed start then leaves this server on a bridge it can use.
                try:
                    new_runtime, owner, process, process_record = create_private_runtime(_find_free_port())
                except Exception as exc:
                    return {"ok": False, "error": "Starting a new private bridge failed: {}. Nothing was "
                            "stopped: this server still uses its current bridge.".format(exc)}
                if not _cleanup(stop_games=False):
                    from .session_runtime import cleanup_private_runtime
                    if terminate_owned_process(process_record):
                        cleanup_private_runtime(new_runtime, process_record)
                    from .action_outcome import refusal
                    return refusal("previous_game_retained",
                                   "Clean up the previous owned game before starting another bridge",
                                   _tool_error=True)
                _owned_bridge_ref[0] = process
                _owned_process_ref[0] = process_record
                _owned_client_ref[0] = owner
                dedicated = BridgeClient(new_runtime.binding.bridge_url, credential=new_runtime.credentials.launcher)
                dedicated.session_runtime = new_runtime
                _ctx_ref[0] = HandlerContext(client=dedicated, games_dir=games_dir)
                client.reset_binding()
                client.bridge_url = new_runtime.binding.bridge_url
                client.bind_credential(new_runtime.credentials.launcher)
                client.session_runtime = new_runtime
                _state.update(owned_bridge=process, shared_bridge=False, slot=None, game=None)
            elif args.get("url") or args.get("session_file"):
                if not args.get("session_file"):
                    from .action_outcome import refusal
                    return refusal("session_file_required",
                                   "Provide a provisioned session_file for the target bridge.", _tool_error=True)
                def release_other(binding):
                    if _owned_process_ref[0] is not None:
                        owned = _ctx_ref[0].client.session_runtime.binding
                        if binding.bridge_launch_id == owned.bridge_launch_id:
                            return True
                    return _cleanup(stop_games=False)

                switch_bridge_credential(client, args.get("url"), args["session_file"], release=release_other)
                if _owned_process_ref[0] is None:
                    _owned_bridge_ref[0] = _owned_client_ref[0] = _ctx_ref[0] = None
                    _state.update(owned_bridge=None, shared_bridge=True)
                _state.update(slot=None, game=None)
                _rebind_after_bridge_connect()
            return {"ok": True, "bridge_url": client.bridge_url, "bridge_up": client.is_up()}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def invalid_format_refusal():
        from .action_outcome import refusal
        return refusal("invalid_argument", "Invalid format; use {}.".format(
            ", ".join(RESULT_FORMATS[:-1]) + " or " + RESULT_FORMATS[-1]), _tool_error=True)

    def session_format():
        """The session's reply format now, debug included."""
        # Handlers compose json and debug alike (ctx.output_format is
        # "json"); the session chose the full envelope.
        if ctx.output_format == "json" and _state.get("debug_json"):
            return "debug"
        return ctx.output_format

    def call_format(name, arguments, output_format):
        """The one format a reply to this call renders in.

        output_format is the session format the call took (session_format()).
        """
        # set_format's format argument is the new setting, not a per-call
        # override; its reply follows the session format.
        if name != "set_format" and arguments.get("format"):
            return arguments["format"]
        return output_format

    def historical_visual_reply(name, arguments, result, visuals, reply, output_format):
        """Render a recovered text reply again, without its old controls.

        Its text was prepared as a current surface. The text renderer drops
        the controls of a historical result; the pictures stay the ones the
        prepared reply selected. None when a picture cannot be placed again.
        """
        images = {}
        for part in reply.content:
            if part.type == 'image':
                sequence = (part.meta or {}).get('vnflight/visual-sequence')
                if sequence is None:
                    return None
                images[sequence] = part.data
        frames = [dict(frame, image=images[frame.get('seq')]) if frame.get('seq') in images else frame
                  for frame in visuals.get('visual_frames', [])]
        if sum(1 for frame in frames if frame.get('image')) != len(images):
            return None
        # No byte budget again: the prepared reply already chose these
        # pictures and the reader's cursor moved past them.
        page = dict({k: v for k, v in visuals.items() if k != '_prepared_reply'},
                    visual_frames=frames, reply_bytes=None)
        rebuilt = tool_result(name, arguments, dict(result, _visual_observations=page), output_format)
        rebuilt.content.extend(part for part in reply.content
                               if part.type == 'text' and part.text == _MORE_MOTION_SAMPLES)
        return rebuilt

    def tool_result(name, arguments, result, output_format):
        from .action_outcome import mcp_tool_failed
        from .visual_history import image_content_kwargs
        visuals = result.get('_visual_observations') if isinstance(result, dict) else None
        if visuals is not None and visuals.get('_prepared_reply') is not None:
            reply = CallToolResult(**visuals['_prepared_reply'])
            if (result.get('surface_current') is False
                    and call_format(name, arguments, output_format) in ('text', 'quiet')):
                rebuilt = historical_visual_reply(name, arguments, result, visuals, reply, output_format)
                if rebuilt is not None:
                    return rebuilt
            if result.get('surface_current') is False:
                # Cancellation recovery reclassifies the already assembled
                # observation as historical without dropping its selected images.
                from .visual_history import annotate_image_batch
                for part in reply.content:
                    if part.type == 'text' and not (part.meta or {}).get('vnflight/motion-caption'):
                        try:
                            payload = json.loads(part.text)
                        except ValueError:
                            continue
                        if isinstance(payload, dict):
                            part.text = json.dumps(_cancelled_public_result(payload), ensure_ascii=True)
                reply.content.insert(0, TextContent(type='text', text='Historical result; its controls are not current.'))
                reply.content = annotate_image_batch(reply.content)
            return reply
        if visuals is not None:
            result = {k: v for k, v in result.items() if k != '_visual_observations'}
        if isinstance(result, dict) and 'screenshot_base64' in result:
            content = [ImageContent(**image_content_kwargs(result['screenshot_base64']))]
        else:
            content = [TextContent(type='text', text=_mcp_result_text(
                name, {key: value for key, value in arguments.items() if key != "format"},
                result, call_format(name, arguments, output_format)))]
        if visuals is not None:
            from .visual_history import FrameCaption, interleaved_visual_items, visual_content_items
            mode = call_format(name, arguments, output_format)
            if len(content) == 1 and content[0].type == 'text':
                items = interleaved_visual_items(content[0].text, result, visuals,
                    enabled=mode in ('text', 'quiet'), debug=mode == 'debug')
                content = []
            else:
                items = visual_content_items(visuals, debug=mode == 'debug')
            frames = iter(f for f in visuals.get('visual_frames', []) if f.get('image'))
            for kind, value in items:
                if kind == 'motion':
                    from .visual_motion import motion_caption
                    content.append(TextContent(type='text', text=motion_caption(value['motion'],
                        earlier_narration=value.get('_earlier_narration', False)),
                        _meta={'vnflight/motion-caption': value['seq']}))
                elif kind == 'image':
                    image = ImageContent(**image_content_kwargs(value))
                    frame = next(frames)
                    image.meta = dict(getattr(image, 'meta', None) or {}, **{'vnflight/visual-sequence': frame.get('seq')})
                    if frame.get('motion'):
                        image.meta['vnflight/motion'] = frame['motion']
                    content.append(image)
                elif isinstance(value, FrameCaption):
                    content.append(TextContent(type='text', text=str(value),
                        _meta={'vnflight/motion-caption': value.sequence}))
                else:
                    content.append(TextContent(type='text', text=value))
            for frame in visuals.get('visual_frames', []):
                if frame.get('motion') and frame.get('image_unavailable'):
                    motion = frame['motion']
                    # An open (version 2) sample has no total yet.
                    number = ('{}/{}'.format(motion['frame'], motion['frames']) if 'frames' in motion
                              else str(motion['frame']))
                    content.append(TextContent(type='text', text=(
                        'Motion sample {} is unavailable; its image could not be retained.'.format(number))))
        from .visual_history import annotate_image_batch
        automatic = visuals is not None and 'screenshot_base64' not in result
        return CallToolResult(content=annotate_image_batch(content,
            reply_bytes=visuals.get('reply_bytes', 16 * 1024**2) if automatic else None),
            isError=mcp_tool_failed(name, result))

    def prepare_visual_reply(name, arguments, result, page):
        from .action_outcome import finalize_action_result
        from .visual_motion import defer_reply_frames
        # handle_tool finalizes the verdict after this lane step; the prepared
        # reply is returned as-is, so it carries the same final verdict.
        if arguments.get('_reply_format'):
            arguments = dict(arguments, format=arguments['_reply_format'])
        reply = tool_result(name, arguments, finalize_action_result(dict(result, _visual_observations=page)),
                            session_format())
        retained = {(part.meta or {}).get('vnflight/visual-sequence')
                    for part in reply.content if part.type == 'image'}
        retained.update(f['seq'] for f in page.get('visual_frames', []) if f.get('image_unavailable'))
        motion = any(f.get('motion') for f in page.get('visual_frames', []))
        defer_reply_frames(page, retained)
        if page.get('deferred_frames') and motion:
            reply.content.append(TextContent(type='text', text=_MORE_MOTION_SAMPLES))
        return reply.model_dump(mode='json', by_alias=True, exclude_none=True)

    ctx.visual_reply_prepare = prepare_visual_reply

    async def tool_work(name, arguments, callback, output_format):
        from .call_scope import run_cancellable
        source = dict(bridge_url=client.bridge_url, slot=client.slot_prefix)
        identity = object()
        with _cancelled_replies_lock:
            observation_epoch = _cancelled_observation["epoch"]

        def mark_cancelled():
            with _cancelled_replies_lock:
                _cancelled_workers.add(identity)
                _cancelled_observation["epoch"] += 1
                _cancelled_observation["required"] = True
                _cancelled_observation["unreachable"] = False

        def retain(result):
            # Store only the same scrubbed public envelope the caller would
            # have received. Never retain raw input arguments in this queue.
            # The worker always leaves the settling set, even when rendering
            # its reply raises; otherwise every later call reads as settling.
            try:
                public = tool_result(name, arguments, _cancelled_public_result(result), output_format)
                if name == "launch" and isinstance(result, dict) and result.get("ok"):
                    _state["game"] = arguments.get("game_id")
                with _cancelled_replies_lock:
                    _cancelled_replies.append(dict(
                        tool=name, source=source, result=public.model_dump(mode="json", by_alias=True, exclude_none=True),
                        format=call_format(name, arguments, output_format)))
            finally:
                with _cancelled_replies_lock:
                    _cancelled_workers.discard(identity)
                    if (not _cancelled_workers and _cancelled_observation["recovered_epoch"]
                            == _cancelled_observation["epoch"]):
                        # The binding was replaced while this worker finished.
                        _cancelled_observation["required"] = False

        result = await run_cancellable(callback, retain,
            # Already-running lifecycle work must finish its owned cleanup.
            interrupt_observation=name not in {"launch", "stop", "bridge_connect"},
            on_cancelled=mark_cancelled)
        # Dequeuing a receipt is not permission for a simultaneous act. Only a
        # completed fresh state read (or explicit lifecycle recovery) clears
        # the barrier, and never a read overtaken by another cancellation.
        fresh_state = (name == "state" and isinstance(result, dict)
                       and ((not result.get("error") and "controls" in result)
                            or (result.get("reason") == "no_game_bound"
                                and not client.slot_prefix))
                       and not result.get("_state_unavailable")
                       and not (result.get("_data") or {}).get("_state_unavailable"))
        # A bridge_connect that changed nothing (including our own session) is
        # not lifecycle recovery and must not skip the fresh state read. A
        # launch binds a new game: the old game's barrier does not carry over.
        # Nor does a stop that detached it; a stop of another game keeps it.
        recovered_binding = (
            isinstance(result, dict) and result.get("ok") is True
            and (name == "launch" or (name == "stop" and not _stop_left_game_bound(result))
                 or (name == "bridge_connect"
                 and not result.pop("_binding_preserved", False) and any(
                (arguments or {}).get(key) for key in ("start", "url", "session_file")))))
        # A terminal state reply is the current state too: no surface is left
        # to act on, and only lifecycle tools (launch among them) can move on.
        # Without this, launch stays refused "call state()" forever.
        terminal_state = (name == "state" and isinstance(result, dict)
                          and result.get("reason") == "reservation_ended")
        # No answer (bridge_unavailable) is not proof: one dropped reply or a
        # slow read looks the same, and the game may still show a surface.
        if name == "state" and isinstance(result, dict):
            with _cancelled_replies_lock:
                if observation_epoch == _cancelled_observation["epoch"]:
                    _cancelled_observation["unreachable"] = (
                        result.get("reason") == "bridge_unavailable")
        if fresh_state or terminal_state or recovered_binding:
            with _cancelled_replies_lock:
                # A stop or reconnect replaced the binding that a recovered
                # reply describes: that reply is still delivered (next call),
                # but no further state read is owed after it.
                if (observation_epoch == _cancelled_observation["epoch"]
                        and not _cancelled_workers
                        and (recovered_binding or not _cancelled_replies)):
                    _cancelled_observation["required"] = False
                elif recovered_binding and observation_epoch == _cancelled_observation["epoch"]:
                    # Workers still finishing: the last one to end clears it.
                    _cancelled_observation["recovered_epoch"] = observation_epoch
        return result

    # input_text arguments observers may see as sent, each only with a value
    # of its own type; anything else may hold typed text.
    _INPUT_TEXT_PUBLIC_ARGUMENTS = {
        "wait": lambda value: isinstance(value, bool),
        "timeout": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
        "request_id": lambda value: isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", value),
        "format": lambda value: isinstance(value, str) and value in RESULT_FORMATS,
    }

    def _notify_observers(name, arguments, result):
        public_arguments = {key: value for key, value in (
            arguments if isinstance(arguments, dict) else {}).items()
                            if not str(key).startswith("_")}
        if name == "input_text":
            # Typed text may be a password, under whatever name the caller
            # sent it. Observers get the string text's length only, and every
            # argument outside the known non-secret ones is redacted.
            for key, value in list(public_arguments.items()):
                if key == "text" and isinstance(value, str):
                    public_arguments[key] = "[redacted: {} characters]".format(len(value))
                elif not (key in _INPUT_TEXT_PUBLIC_ARGUMENTS and _INPUT_TEXT_PUBLIC_ARGUMENTS[key](value)):
                    public_arguments[key] = "[redacted]"
            if isinstance(result, dict) and result.get("masked") and "value" in result:
                result = dict(result, value="[redacted]")
        for observer in observers:
            # The lookup is guarded too: a raising property or __getattr__
            # must not change the reply or silence later observers.
            on_tool_result = _observer_method(observer, "on_tool_result")
            if on_tool_result is not None:
                try:
                    on_tool_result(name, public_arguments, result)
                except Exception:
                    pass

    # Set per CallToolRequest by the SDK boundary below; handle_call_tool marks
    # it once it has reported the call, so a reply the SDK composes on its own
    # (an input-schema refusal) is reported there instead, never twice.
    observed_call = contextvars.ContextVar("vnflight_observed_call", default=None)
    _CANCELLED_CALL = {"cancelled": True, "error": "Request cancelled", "_tool_error": True}

    @server.call_tool()
    async def handle_call_tool(name: str, arguments: dict | None) -> CallToolResult:
        # Every reply, early or not, passes through here so observers see
        # each completed call exactly once.
        record = {"arguments": arguments or {}}
        marker = observed_call.get()
        if marker is not None:
            marker["observed"] = True
        try:
            return await _answer_call(name, arguments, record)
        except Exception as exc:
            record["result"] = {"error": str(exc), "_tool_error": True}
            raise
        except anyio.get_cancelled_exc_class():
            # The client cancelled: the SDK answers "Request cancelled". A
            # result that arrives later is recovered on a later call but never
            # reported again, nor under that later call's name.
            record["result"] = dict(_CANCELLED_CALL)
            raise
        finally:
            if observers and "result" in record:
                _notify_observers(name, record["arguments"], record["result"])

    sdk_call_handler = (getattr(server, "request_handlers", None) or {}).get(CallToolRequest)
    if observers and sdk_call_handler is not None:
        async def observed_call_handler(request):
            # The SDK validates arguments against the tool schema and replies
            # itself without calling handle_call_tool; report that reply here.
            marker = {"observed": False}
            params = getattr(request, "params", None)
            token = observed_call.set(marker)
            try:
                reply = await sdk_call_handler(request)
            except anyio.get_cancelled_exc_class():
                if not marker["observed"]:
                    _notify_observers(getattr(params, "name", None), getattr(params, "arguments", None) or {},
                                      dict(_CANCELLED_CALL))
                raise
            finally:
                observed_call.reset(token)
            if not marker["observed"]:
                name = getattr(params, "name", None)
                result = getattr(reply, "root", reply)
                dump = getattr(result, "model_dump", None)
                result = dump(mode="json") if callable(dump) else result
                if name == "input_text":
                    # The SDK's validation message can quote the typed value.
                    result = {"isError": True, "content": [{"type": "text", "text": (
                        "Input validation error (details withheld: they may quote typed text)")}]}
                _notify_observers(name, getattr(params, "arguments", None) or {}, result)
            return reply
        server.request_handlers[CallToolRequest] = observed_call_handler

    async def _answer_call(name, arguments, record):
        # The format this call composes and renders in. A set_format that
        # completes while the call runs applies from the next call: never
        # render a reply composed for one format in another.
        call_session_format = session_format()

        def respond(result, render_arguments=None, output_format=None):
            # The structured result this reply renders; observers get it.
            record.update(arguments=arguments, result=result)
            return tool_result(name, arguments if render_arguments is None else render_arguments,
                               result, output_format or call_session_format)

        def respond_rendered(reply):
            # A reply composed here, not rendered from one result.
            dump = getattr(reply, "model_dump", None)
            record.update(arguments=arguments, result=dump(mode="json") if callable(dump) else reply)
            return reply

        arguments = arguments or {}
        try:
            arguments = normalize_tool_arguments(arguments)
        except ValueError as exc:
            arguments = arguments if isinstance(arguments, dict) else {}
            return respond({"error": str(exc), "_tool_error": True})
        if name != "set_format" and arguments.get("format") and arguments["format"] not in RESULT_FORMATS:
            # An unknown per-call format is refused before anything runs; the
            # reply reads in the session format.
            return respond(invalid_format_refusal(), {})
        if name in ("act", "adjust", "drag"):
            if "timeout" in arguments:
                from .action_outcome import refusal
                return respond(refusal(
                    "invalid_argument",
                    "Use result_timeout for action tools; timeout is for wait and input_text.",
                    _tool_error=True))
            arguments = stamp_act_invocation(
                arguments, server_instance_id)
        if name not in active_tool_names:
            from .action_outcome import refusal
            return respond(refusal(
                "tool_not_enabled", "tool_not_enabled",
                tool=name, capabilities=sorted(active_capabilities)))

        if name not in {"stop", "bridge_connect"}:
            from .action_outcome import refusal
            with _cancelled_replies_lock:
                recovered = _cancelled_replies.popleft() if _cancelled_replies else None
                cancelled_pending = bool(_cancelled_workers)
            if recovered is not None:
                # Deliver what cancellation hid before accepting another
                # gameplay command. The requested tool has not been executed.
                # Media remains MCP media, not a base64 string buried in JSON.
                recovered = dict(recovered, result=dict(recovered["result"]))
                recovered_format = recovered.pop("format", None)
                prior_content = recovered["result"].get("content", [])
                images = [ImageContent(**part) for part in prior_content if part.get("type") == "image"]
                recovered["result"]["content"] = [
                    part for part in prior_content if part.get("type") != "image"]
                with _cancelled_replies_lock:
                    refresh_owed = _cancelled_observation["required"]
                # Name the step this server offers, and only when one is owed
                # (a stop or reconnect can have released the state barrier).
                message = ("A cancelled call finished. Read its recovered result below. "
                           "The new request was not run" + (
                               "; {} before choosing another action.".format(_cancelled_refresh_step())
                               if refresh_owed else "."))
                # Observers already heard the cancelled call. Its late result
                # belongs to that call, so this call reports only that it did
                # not run, never the recovered result under its own name.
                observed = refusal("cancelled_call_recovered", requested_tool=name,
                                   requested_tool_was_run=False, recovered_tool=recovered["tool"],
                                   message=message)
                if call_format(name, arguments, call_session_format) in ("text", "quiet"):
                    # The recovered reply keeps the format it was rendered in;
                    # text carries its error flag and source, which JSON nests.
                    source = recovered.get("source") or {}
                    origin = " ".join(part for part in (
                        "slot {}".format(source["slot"]) if source.get("slot") else "",
                        "at {}".format(source["bridge_url"]) if source.get("bridge_url") else "") if part)
                    header = "{}\n\nRecovered result of {}():{}".format(
                        message, recovered["tool"], "\nSource: {}.".format(origin) if origin else "")
                    # Keep the recovered blocks in their order, so each
                    # picture stays next to the lines it belongs to.
                    content = [ImageContent(**part) if part.get("type") == "image"
                               else TextContent(**part)
                               for part in prior_content]
                    # A caption's own mark must not cover the header.
                    if content and content[0].type == "text" and not content[0].meta:
                        content[0] = TextContent(type="text", text=header + "\n" + content[0].text)
                    else:
                        content.insert(0, TextContent(type="text", text=header + "\n"))
                    reply = respond_rendered(CallToolResult(
                        isError=recovered["result"].get("isError") is True, content=content))
                    record["result"] = observed
                    return reply
                # JSON: the recovered reply nests as a field of this call's
                # refusal; as in text, its error flag is the recovered call's.
                # A reply rendered as JSON nests as its object, not a string.
                texts = [part.get("text", "") for part in recovered["result"]["content"]]
                body = "\n".join(texts)
                if recovered_format in ("json", "debug"):
                    # A reply prepared with pictures carries its JSON object
                    # among caption lines; those stay with it as notes.
                    objects, notes = [], []
                    for text in texts:
                        try:
                            parsed = json.loads(text)
                        except ValueError:
                            parsed = None
                        if isinstance(parsed, dict):
                            objects.append(parsed)
                        else:
                            notes.append(text)
                    if len(objects) == 1:
                        body = dict(objects[0], **({"recovered_notes": notes} if notes else {}))
                recovered = dict(tool=recovered["tool"], source=recovered.get("source"),
                                 isError=recovered["result"].get("isError") is True, result=body)
                reply = respond(refusal(
                    "cancelled_call_recovered", recovered_cancelled_call=recovered,
                    requested_tool=name, requested_tool_was_run=False, message=message))
                record["result"] = observed
                return CallToolResult(isError=recovered["isError"],
                                      content=[*reply.content, *images])
            if cancelled_pending:
                return respond(refusal(
                    "cancelled_call_settling", requested_tool=name, requested_tool_was_run=False,
                    message="A cancelled call is finishing. Cancellation does not undo submitted work. "
                            "Call {} shortly to recover its result before another action. "
                            "The new request was not run.".format(
                                "state()" if "state" in active_tool_names else "this tool again")))

            refused = cancelled_admission(name, arguments)
            if refused is not None:
                return respond(refused)

        # Handle local-only tools.
        if name == "bridge_connect":
            result = await tool_work(name, arguments,
                lambda: run_presentation_transition(
                    ctx,
                    lambda: _handle_bridge_connect(arguments),
                    reset_context=bool(
                        arguments.get("url") or arguments.get("session_file") or arguments.get("start")),
                    transition_name="bridge_connect",
                    # Rebinding is a recovery move: a bridge that stopped
                    # answering is exactly what wedges the wait holding the
                    # lane, so bridge_connect preempts rather than refusing.
                    preemptible=True,
                    params=arguments,
                ), call_session_format
            )
            return respond(result)

        if name == "set_format":
            fmt = arguments.get("format")
            anomalies = arguments.get("anomalies")
            from .act_settle import clamp_story_window
            window = arguments.get("story_window")
            if window is not None and clamp_story_window(window) is None:
                from .action_outcome import refusal
                return respond(refusal("invalid_argument", "Invalid story_window; use a number of seconds",
                                       _tool_error=True), {})
            if fmt is not None and fmt not in RESULT_FORMATS:
                return respond(invalid_format_refusal(), {})
            if anomalies is not None and anomalies not in ANOMALY_VISIBILITY_MODES:
                from .action_outcome import refusal
                return respond(refusal("invalid_argument", "Invalid anomalies level; use off, errors or all",
                                       _tool_error=True), {})
            def change_format():
                if fmt is not None:
                    # Handlers compose one JSON envelope; debug shows it whole.
                    ctx.output_format = handler_format(fmt)
                    _state["debug_json"] = fmt == "debug"
                if anomalies is not None:
                    ctx.anomaly_visibility = anomalies
                if window is not None:
                    ctx.story_window = clamp_story_window(window)
                from .act_settle import story_handback_seconds
                effective = story_handback_seconds(float("inf"), _story_window(ctx))
                return dict(ok=True, format=session_format(), anomalies=ctx.anomaly_visibility,
                            story_window_seconds=effective,
                            act_story_window_seconds=effective)
            result = await tool_work(name, arguments, lambda: run_presentation_transition(
                ctx, change_format, transition_name="set_format"), call_session_format)
            # The reply reads in the format now in force. set_format's own
            # format argument is that setting, not a per-call override: a
            # refused change replies in the session format still in force.
            return respond(result, {}, session_format())

        if name in _TRANSPORT_BOUNDED_TOOLS:
            arguments = dict(arguments)
            now = time.monotonic()
            arguments["_transport_deadline"] = (
                now + _MCP_TOOL_MUTATION_BUDGET_S)
            # act settles on the same result budget wait does: its settle
            # policy polls until the deadline, so it must be told what the
            # deadline is instead of falling back to a bare 60 s.
            if name in ("wait", "act", "adjust", "drag"):
                arguments["_result_deadline"] = arguments[
                    "_transport_deadline"]
            arguments["_response_deadline"] = (
                now + _MCP_TOOL_RESPONSE_BUDGET_S)

        # Standalone policy: stop existing game before launching a new one.
        # Only in private bridge mode — shared bridge may have other players.
        if name == "launch" and not _state.get("shared_bridge"):
            # The launch handler performs pre-stop, detach, and launch while
            # holding one presentation-call ownership lock. Lazy attachment
            # also runs inside that lock, so do not predicate this policy on
            # the pre-dispatch slot binding.
            arguments = apply_private_launch_policy(
                name,
                arguments,
                shared_bridge=bool(_state.get("shared_bridge")),
            )

        try:
            def dispatch():
                # Only an unbound call needs this short binding transition.
                # Bound recovery must remain available outside a busy lane,
                # and lifecycle tools must enter their preemption path once.
                if name in _TOOLS_NEEDING_A_GAME and not client.slot_prefix:
                    def attach():
                        _ensure_attached()
                        if not client.slot_prefix and (_state.get("game") or _bridge_answers()):
                            return unbound_game_error(name, _state.get("game"), active_tool_names)
                    refused = run_presentation_transition(ctx, attach, transition_name="lazy_attach")
                    if refused is not None:
                        return refused
                # The handler composes in this call's format, as its reply
                # renders. A debug format composes the json envelope; the
                # images prepared inside the call still render as debug.
                fmt = arguments.get("format") or call_session_format
                handler_arguments = (dict(arguments, format=handler_format(fmt), _reply_format=fmt)
                                     if fmt == "debug" else dict(arguments, format=fmt))
                return handle_tool(ctx, name, handler_arguments,
                                   admission_check=lambda: cancelled_admission(name, arguments, probe=True))
            result = await tool_work(name, arguments, dispatch, call_session_format)
        except Exception as e:
            result = {"error": str(e), "_tool_error": True}

        # Track launched game for future auto-connect.
        if name == "launch" and isinstance(result, dict) and result.get("ok"):
            game_id = (arguments or {}).get("game_id")
            if game_id:
                _state["game"] = game_id

        # Text rendering consumes private chronology metadata. Structured
        # output is scrubbed inside the helper before JSON serialization.
        return respond(result)

    async def _run() -> None:
        try:
            async with stdio_server() as (read_stream, write_stream):
                await server.run(
                    read_stream,
                    write_stream,
                    server.create_initialization_options(),
                )
        finally:
            _close_observers()
            _cleanup()

    anyio.run(_run)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def mcp_main(argv: list[str] | None = None, observers: list | tuple | None = None) -> int:
    """Entry point for standalone MCP server mode.

    ``observers`` is passed to ``run_server``; see its docstring.
    """
    parser = argparse.ArgumentParser(
        prog="vnflight-mcp", allow_abbrev=False,
        description="Simple MCP server for playing visual novels via vnflight.",
    )
    parser.add_argument("--bridge", default=None,
                        help="Bridge URL (omit to start a private bridge)")
    parser.add_argument("--game", default=None,
                        help="Game ID or slot to connect to")
    parser.add_argument("--games-dir", default=None,
                        help="Directory containing vnflight.json")
    parser.add_argument("--slot", default=None,
                        help=(
                            "Specific bridge slot ID or game_id to bind this MCP "
                            "session to, within its provisioned reservations."
                        ))
    parser.add_argument(
        "--capabilities",
        default=None,
        help=(
            "Comma-separated tool capability set: play, lifecycle, "
            "diagnostic, admin, or all. Default: play"
        ),
    )
    parser.add_argument(
        "--tools",
        default=None,
        help=(
            "Comma-separated exact tool allowlist. Tools must also be enabled "
            "by --capabilities."
        ),
    )
    parser.add_argument("--session-file", default=None)
    reject_token_arguments(parser, sys.argv[1:] if argv is None else argv)
    args, unknown = parser.parse_known_args(argv)
    if unknown:
        parser.error("Unrecognized arguments. Use --help for supported options.")

    try:
        run_server(
            bridge_url=args.bridge,
            game=args.game,
            slot=args.slot,
            session_file=args.session_file,
            capabilities=args.capabilities,
            tools=args.tools,
            games_dir=args.games_dir,
            observers=observers,
        )
    except CredentialError as exc:
        # Same refusal as `vnflight mcp`, not a traceback.
        print("MCP startup refused: " + str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(mcp_main())
