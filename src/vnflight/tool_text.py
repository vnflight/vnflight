"""Readable text for every public tool result, shared by MCP and the CLI.

``render_tool_text(name, result)`` is the one wording set: the MCP server
renders every tool through it in text/quiet format, and the CLI renders the
same tools' bodies through it. Story and action tools keep the shared story
renderer (``render_tool_result_text``); every other tool has a renderer here.

Rules every renderer follows: a refusal, failure, unconfirmed or pending
result renders through the shared verdict wording first (never as success,
never dropping its error or warning), then only the fields the agent needs to
act on it. A success says what happened and what to do next, and keeps the
values a later call needs (the physical save slot, the game id, cursors).
JSON output never comes from here (friendly JSON: vnflight.result_json).
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable

from .action_outcome import action_outcome, action_verdict, resume_ids
from .format import _TEXT_INTERFACE, _bold, _cyan, _dim, _green, _yellow, tool_ref
from .handlers import render_tool_result_text, strip_internal_result_fields
from .render_text import display_number, render_game_label, render_game_text
from .result_json import STORY_KEYS
from .shim_schema import transport_health

_NO_EVENTS = "(no new events)"

# Tools whose text is the story renderer's: they return the screen or story
# they lead to. Action tools also lead with their outcome.
STORY_TEXT_TOOLS = frozenset({"wait", "state"})
ACTION_TEXT_TOOLS = frozenset({
    "act", "adjust", "drag", "input_text", "back", "back_all", "rewind", "replay", "advance", "load"})

# Story a non-story tool can return alongside its own result (a save that
# also delivers the lines and choice the game showed meanwhile).
_STORY_KEYS = STORY_KEYS

# Notices that lead a successful tool's own text, worded by the shared renderer.
_NOTICE_KEYS = ("transport", "warning", "anomaly_note")

# Bookkeeping that a readable body leaves out (debug JSON keeps every field).
_BODY_SKIP = frozenset({
    "type", "command", "success", "ok", "nonce", "command_nonce", "confirmed",
    "action_outcome", "read_only", "message", "warning", "transport_command",
})


def _quoted(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False) if isinstance(value, str) else str(value)


def _ref_with_value(name: str, key: str, value: Any) -> str:
    """Name a call carrying one value: a named MCP argument, a CLI positional."""
    if _TEXT_INTERFACE[0] == "mcp":
        return tool_ref(name, **{key: value})
    return tool_ref(name, value)


def _scalar(value: Any) -> str:
    if isinstance(value, str):
        return render_game_text(value)
    if value is None or isinstance(value, bool):
        return json.dumps(value)
    return str(value)


def _body_lines(value: Any, indent: int = 0) -> list[str]:
    """Every field as indented ``key: value`` lines (a diagnostic body)."""
    pad = " " * indent
    if isinstance(value, dict):
        if not value:
            return [pad + "(none)"]
        lines = []
        for key, item in value.items():
            if isinstance(item, (dict, list)) and item:
                if isinstance(item, list) and all(not isinstance(row, (dict, list)) for row in item):
                    lines.append("{}{}: {}".format(pad, key, ", ".join(_scalar(row) for row in item)))
                    continue
                lines.append("{}{}:".format(pad, key))
                lines.extend(_body_lines(item, indent + 2))
            elif isinstance(item, (dict, list)):
                lines.append("{}{}: (none)".format(pad, key))
            else:
                lines.append("{}{}: {}".format(pad, key, _scalar(item)))
        return lines
    if isinstance(value, list):
        lines = []
        for item in value:
            nested = _body_lines(item, indent + 2)
            first = nested[0][indent + 2:] if nested else ""
            lines.append("{}- {}".format(pad, first))
            lines.extend(nested[1:])
        return lines or [pad + "(none)"]
    return [pad + _scalar(value)]


def _public_body(result: dict, skip: frozenset = _BODY_SKIP) -> dict:
    # Story keys are rendered once, as story, after the tool's own lines.
    skip = skip | frozenset(_STORY_KEYS)
    public = strip_internal_result_fields(result)
    return {key: value for key, value in public.items() if key not in skip}


NO_EVENTS = _NO_EVENTS


def verdict_fallback(result: dict) -> str | None:
    """What a result says when its rendering is only "(no new events)".

    The one sentinel fallback of MCP and CLI text: a result that was not
    applied never reads as "(no new events)"; it says its verdict with its
    message or reason. An applied result with nothing to say returns None.
    """
    kind = action_verdict(result).kind
    message = result.get("message")
    message = render_game_text(message) if isinstance(message, str) and message else None
    if kind == "pending":
        return "Accepted; completion is still pending." + ("\n" + message if message else "")
    if message:
        return message
    if kind == "applied":
        return None
    reason = result.get("reason")
    if isinstance(reason, str) and reason:
        return render_game_text(reason)
    return {"refused": "Request refused.", "failed": "Request failed.",
            "unconfirmed": "Outcome unconfirmed; inspect state before acting again."}[kind]


def resume_guidance(name: str | None, result: dict, arguments: dict | None = None) -> str | None:
    """How to resume with the id a refusal names, in the reader's syntax.

    The one wording for ``resume_with``. A CLI retry_guidance (an exact shell
    line) already says it; a tool that cannot take the id back gets nothing.
    In MCP the call repeats the refused call's ``arguments`` only when the
    refusal says the id is that call's own (``same_call``); any other id
    (a pending load's, an input's original request) resumes alone, since
    different arguments beside it are refused again.
    """
    ids = resume_ids(name, result)
    if not ids or result.get("retry_guidance"):
        return None
    key, value = next(iter(ids.items()))
    if _TEXT_INTERFACE[0] == "mcp":
        arguments = arguments or {}
        if result["resume_with"].get("same_call") is True:
            # An input resumes only with the text it was first sent with,
            # which is not echoed back.
            same = {arg: given for arg, given in arguments.items()
                    if arg not in ("format", "text", key) and not arg.startswith("_")}
        else:
            same = {arg: arguments[arg] for arg in _RESUME_KEEPS.get(name, ()) if arg in arguments}
        return "Resume with {}{}.".format(tool_ref(name, **same, **{key: value}),
                                          " and its original text" if key == "request_id" else "")
    if key == "request_id":
        # The CLI keeps the pending input in its session file.
        return '{} again with the identical text (request_id "{}").'.format(tool_ref(name, verb="Run"), value)
    command = ((arguments or {}).get("name") or result.get("command")) if name == "command" else name
    if name in ("set_profile", "auto_skip"):
        command = "set"
    if (command == "act" or not isinstance(command, str)
            or not re.fullmatch(r"[a-zA-Z0-9_.:-]+", command)
            or not re.fullmatch(r"[a-zA-Z0-9_.:-]+", value)):
        # Raw act is not a command-result lookup. Also avoid suggesting
        # shell syntax for values this CLI hint cannot safely reproduce.
        return "Inspect the current state before retrying the original call."
    if result["resume_with"].get("same_call") is True and (
            name in ("save", "load", "set_profile", "auto_skip", "command", "rewind")
            or any(arg not in ("format", key) and not arg.startswith("_") for arg in arguments or ())):
        # A nonce alone looks up the original command. Never reconstruct
        # a partial mutation from public arguments (e.g. a named save).
        return ("Check the original command in the same session with {}. "
                "Keep the original arguments and nonce for any retry.").format(
                    tool_ref("cmd", command, command_nonce=value))
    return "Resume with {}.".format(tool_ref("cmd", command, command_nonce=value))


# The arguments a resume by another call's id still needs: command names
# the command its nonce resumes.
_RESUME_KEEPS = {"command": ("name",)}


def _refusal_field_lines(result: dict, shown: str, name: str | None = None,
                         arguments: dict | None = None) -> list[str]:
    """Fields a refusal carries that the agent needs to act on it."""
    lines = []
    capabilities = result.get("capabilities")
    if isinstance(capabilities, (list, tuple)) and capabilities:
        line = "Enabled capabilities: {}.".format(", ".join(str(row) for row in capabilities))
        if line not in shown and "capabilities: " not in shown:
            lines.append(line)
    line = resume_guidance(name, result, arguments)
    if line and line not in shown:
        lines.append(line)
    return lines


def _succeeded(result: dict) -> bool:
    return not result.get("error") and action_verdict(result).kind == "applied"


# ---------------------------------------------------------------------------
# Per-tool success text and failure details
# ---------------------------------------------------------------------------

def _quick_save_effects(result: dict) -> list[str]:
    """What a quick save did to the older quick saves, as a success or a failure.

    The rotation deletes the oldest quick save (dropped_slot); when the
    rotation itself failed partway, that one may have been replaced.
    """
    dropped = result.get("dropped_slot")
    if not result.get("quick_save") or not isinstance(dropped, str) or not dropped:
        return []
    name = result.get("dropped_name")
    return ["The oldest quick save{} in slot {} {}.".format(
        " " + _quoted(render_game_label(name)) if isinstance(name, str) and name else "",
        _quoted(dropped),
        "may have been replaced" if result.get("reason") == "quick_save_rotation_failed"
        else "was deleted to make room")]


# Characters bash or PowerShell treat specially inside double quotes, and
# control characters a reader cannot type back.
_SHELL_UNSAFE_IN_QUOTES = re.compile(r'[\\"$`\x00-\x1f\x7f-\x9f]')


def _replaced_copy_lines(result: dict) -> list[str]:
    """Older copies in other save folders, not shown by the game, that a save with other=true replaced."""
    lines = []
    for copy in _sequence(result.get("replaced_copies")):
        if not isinstance(copy, dict) or not isinstance(copy.get("slot"), str):
            continue
        whose = {"player": "the player's save", "slot": "another vnflight slot's save"}.get(
            copy.get("owner"), "a save that was not yours")
        name = copy.get("name")
        lines.append("An older copy of slot {} in another save folder, {}{}, was replaced too.".format(
            _quoted(copy["slot"]), whose,
            " " + _quoted(render_game_label(name)) if isinstance(name, str) and name else ""))
    return lines


def _save_text(result: dict) -> list[str]:
    slot = result.get("slot")
    if slot and result.get("quick_save"):
        # Like the game's Quick Save, this slot does not keep this save: the
        # next quick save moves it down (or, with no rotation, replaces it).
        moved_to = result.get("next_quick_slot")
        kept = result.get("quick_save_slots")
        lines = ["Quick-saved to slot {}; load it with {} until the next quick save {}, so use {} for a save that stays in its slot. Without a slot, {} returns to the newest quick save.".format(
            _quoted(slot), _ref_with_value("load", "slot", slot),
            "moves it to {}{}".format(_quoted(moved_to), " (up to {} kept)".format(kept) if type(kept) is int else "")
            if isinstance(moved_to, str) and moved_to else "replaces it",
            tool_ref("save", name=...), tool_ref("load"))]
        lines.extend(_quick_save_effects(result))
    else:
        lines = ["Saved to slot {}.".format(_quoted(slot)) if slot else "Saved."]
    if result.get("overwritten"):
        previous = result.get("previous_name")
        lines.append("It replaced the earlier save{} in that slot.".format(
            " " + _quoted(render_game_label(previous)) if isinstance(previous, str) and previous else ""))
    lines.extend(_replaced_copy_lines(result))
    if slot and not result.get("quick_save"):
        name = result.get("_load_name")
        if isinstance(name, str) and name and (
                _TEXT_INTERFACE[0] == "mcp" or not _SHELL_UNSAFE_IN_QUOTES.search(name)):
            # A CLI flag value is quoted like a positional one.
            later = tool_ref("load", name=name if _TEXT_INTERFACE[0] == "mcp" else '"{}"'.format(name))
        else:
            # A name the shell would change inside double quotes (a backslash,
            # quote, $, backtick or control character): its slot loads the
            # same save and is a plain word in every shell.
            later = _ref_with_value("load", "slot", slot)
        lines.append("Load it later with {}.".format(later))
    return lines


def _save_details(result: dict) -> list[str]:
    lines = []
    if isinstance(result.get("existing_name"), str) and result["existing_name"]:
        lines.append("The save already in that slot is named {}.".format(
            _quoted(render_game_label(result["existing_name"]))))
    if result.get("slot") and result.get("reason") not in {
            "quick_save_rotation_failed", "quick_save_rotation_refused"}:
        # A failed rotation wrote nothing to the quick slot; naming it would
        # suggest it holds a save from this call.
        lines.append("Slot: {}".format(_quoted(result["slot"])))
    lines.extend(_quick_save_effects(result))
    # Restoring the earlier save failed: these paths are what to inspect.
    lines.extend("Recovery file: " + str(path) for path in _sequence(result.get("recovery_files")))
    lines.extend("Unresolved location: " + str(path) for path in _sequence(result.get("unresolved_locations")))
    return lines


def _saves_text(result: dict) -> list[str]:
    # The handler words the listing (slot, display name, next page).
    if isinstance(result.get("text"), str):
        return [result["text"]]
    return _body_lines(_public_body(result))


def _launch_text(result: dict) -> list[str]:
    message = result.get("message")
    slot = result.get("slot_id")
    lines = [render_game_text(message) if isinstance(message, str) and message
             else "Launched (slot {}).".format(slot)]
    profile = result.get("profile") or result.get("profile_applied")
    if profile:
        lines.append("Profile {} applied.".format(_quoted(render_game_label(str(profile)))))
    skipped = result.get("profile_skipped_keys")
    if isinstance(skipped, list) and skipped:
        lines.append("Kept by launch options: " + ", ".join(
            "{} ({})".format(row.get("key"), row.get("reason")) for row in skipped if isinstance(row, dict)) + ".")
    if result.get("profile_skipped"):
        lines.append("Default profile {} was not applied.".format(_quoted(str(result["profile_skipped"]))))
    lines.append("Call {} to see the game's first screen.".format(tool_ref("wait")))
    return lines


def _launch_details(result: dict) -> list[str]:
    lines = []
    if result.get("partial_launch") and result.get("slot_id") is not None:
        lines.append("The game may be running in slot {}.".format(result["slot_id"]))
    if result.get("session_file"):
        lines.append("Session file: {}".format(result["session_file"]))
    if result.get("game_id"):
        lines.append("Game: {}".format(result["game_id"]))
    return lines


def _stop_text(result: dict) -> list[str]:
    slot = result.get("slot_id")
    if slot is None and not result.get("game_launch_id") and isinstance(result.get("output"), str):
        return [render_game_text(result["output"]) or "Stopped."]
    where = " in slot {}".format(slot) if slot is not None else ""
    if result.get("cleanup_unconfirmed"):
        # The reservation is stopped; the game's exit is not confirmed.
        lines = ["Stopped the reservation{}; the game's exit is unconfirmed and the cleanup record "
                 "is kept. Stop it again once it has exited before launching another game.".format(where)]
    elif result.get("no_game_running"):
        lines = ["No game was running for this reservation{}; released it.".format(where)]
        elsewhere = result.get("running_elsewhere")
        if isinstance(elsewhere, dict):
            lines.append("{} is still claimed by an earlier session in this data folder ({}); "
                         "if that game is yours, stop it with: {}".format(
                             _quoted(render_game_label(str(elsewhere.get("game_id")))),
                             elsewhere.get("session_file"), elsewhere.get("stop_command")))
    else:
        lines = ["Stopped the game{}.".format(where)]
    lines.extend("Warning: " + render_game_text(str(row)) for row in _sequence(result.get("warnings")))
    return lines


def _stop_details(result: dict) -> list[str]:
    lines = []
    if result.get("slot_id") is not None:
        lines.append("Slot: {}".format(result["slot_id"]))
    if result.get("game_launch_id"):
        lines.append("Launch id: {}".format(result["game_launch_id"]))
    return lines


def _games_text(result: dict) -> list[str]:
    games = result.get("games")
    if isinstance(games, str):
        return [render_game_text(games)]
    if not games:
        hint = result.get("hint")
        return [render_game_text(hint) if isinstance(hint, str) and hint else "No games are configured."]
    lines = ["Available games:"]
    for game in games:
        if not isinstance(game, dict):
            lines.append("  " + _scalar(game))
            continue
        desc = render_game_text(game.get("short_desc") or (
            "(briefing unreadable: {})".format(game["briefing_error"]) if game.get("briefing_error")
            else "(no briefing)"))
        mods = game.get("mods")
        suffix = "  [{}]".format(render_game_text(str(mods))) if mods and mods != "no adapters" else ""
        lines.append("  {:30s} {}{}".format(str(game.get("id")), desc, suffix))
    lines.append("")
    if _TEXT_INTERFACE[0] == "cli":
        lines.append("Use {} for the full briefing.".format(tool_ref("briefing", "<game>", invocation=True)))
    lines.append("Use {} to start playing.".format(_ref_with_value("launch", "game_id", "<game>")))
    return lines


def profile_change_lines(result: dict) -> list[str]:
    """The profile's message, each changed setting and what was kept."""
    message = result.get("message")
    profile = result.get("profile")
    lines = [render_game_text(message) if isinstance(message, str) and message
             else "Profile {} applied.".format(_quoted(str(profile)))]
    for entry in result.get("applied") or ():
        if isinstance(entry, dict) and entry.get("old_value") != entry.get("value"):
            lines.append("  {}: {} → {}".format(entry.get("key"), entry.get("old_value"), entry.get("value")))
    skipped = [row for row in result.get("skipped") or () if isinstance(row, dict)]
    if skipped:
        by_reason = {}
        for row in skipped:
            by_reason.setdefault(row.get("reason"), []).append(str(row.get("key")))
        lines.append("  Kept: " + "; ".join("{} ({})".format(", ".join(keys), reason)
                                            for reason, keys in by_reason.items()))
    return lines


def _profile_details(result: dict) -> list[str]:
    return ["Profile: {}".format(_quoted(str(result["profile"])))] if result.get("profile") else []


def _auto_skip_text(result: dict) -> list[str]:
    value = result.get("value")
    state = "on" if value is True else "off" if value is False else _scalar(value)
    if result.get("mode") == "update":
        line = "Auto-skip of single-choice menus is now {}".format(state)
        old = result.get("old_value")
        if old is not None and old != value:
            line += " (was {})".format("on" if old is True else "off" if old is False else _scalar(old))
        return [line + "."]
    return ["Auto-skip of single-choice menus is {}.".format(state)]


def _mapping(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _sequence(value: Any) -> list:
    """A list as adapters may send it: absent, a single value, or a list."""
    if value is None or value == "":
        return []
    return list(value) if isinstance(value, (list, tuple)) else [value]


def _joined(values: Any, separator: str = ", ") -> str:
    return separator.join(str(value) for value in _sequence(values))


def _fraction(value: Any) -> float:
    """Completion as a 0..1 fraction; "50%" and 50 read as one half."""
    percent = False
    if isinstance(value, str):
        text = value.strip()
        percent = text.endswith("%")
        try:
            value = float(text[:-1] if percent else text)
        except ValueError:
            return 0.0
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
        return 0.0
    return min(value, 100) / 100.0 if percent or value > 1 else float(value)


def _set_format_text(result: dict) -> list[str]:
    parts = []
    if result.get("format"):
        parts.append("Output format: {}.".format(result["format"]))
    if result.get("anomalies"):
        parts.append("Anomaly reporting: {}.".format(result["anomalies"]))
    window = result.get("story_window_seconds")
    act = result.get("act_story_window_seconds")
    if window is not None and act is not None and act != window:
        parts.append("Story windows: act {} s, wait {} s.".format(display_number(act), display_number(window)))
    elif window is not None:
        parts.append("Story window: {} s.".format(
            display_number(window) if isinstance(window, (int, float)) and not isinstance(window, bool)
            else _scalar(window)))
    return [" ".join(parts) or "Settings unchanged."]


def _bridge_connect_text(result: dict) -> list[str]:
    url = result.get("bridge_url")
    if result.get("bridge_up"):
        return ["Connected to the bridge at {}; it is answering.".format(url)]
    return ["Bound to the bridge at {}, but it is not answering yet. Retry once it is up.".format(url)]


def _bridge_connect_details(result: dict) -> list[str]:
    lines = []
    for row in result.get("reservations") or ():
        if isinstance(row, dict):
            lines.append("Reserved: slot {}, game {} ({}).".format(
                row.get("slot_id"), row.get("game_id"), row.get("status")))
    return lines


def _recover_transport_text(result: dict) -> list[str]:
    lines = []
    message = result.get("message")
    if isinstance(message, str) and message:
        lines.append(render_game_text(message))
    transport = result.get("transport")
    if isinstance(transport, dict):
        health = transport_health(transport)
        if health["message"] not in lines:
            lines.append("Transport: " + health["message"])
        state = transport.get("state", "healthy")
        if state != "healthy":
            lines.append("Delivery state: {}{}.".format(state, (
                "; suspension id " + str(transport["suspension_id"])) if transport.get("suspension_id") else ""))
    rest = _public_body(result, _BODY_SKIP | {"transport", "recovery"})
    if rest:
        lines.extend(_body_lines(rest))
    return lines or ["Receipt delivery has nothing to recover."]


def _progress_text(result: dict) -> list[str]:
    return progress_report_lines(result) or ["(no progress data)"]


def progress_report_lines(result_data: dict, *, graph: bool = False) -> list[str]:
    """The readable progress report (phase, nodes, choices, stats, ending)."""
    interpreted = _mapping(result_data.get("interpreted", result_data))

    def display_fields(value):
        if isinstance(value, str):
            return render_game_label(value)
        if isinstance(value, dict):
            return {key: display_fields(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [display_fields(item) for item in value]
        return value
    interpreted = display_fields(interpreted)
    lines = []
    phase = interpreted.get("phase", "")
    if phase:
        lines.append(f"Phase: {_cyan(str(phase))}")

    nodes = _mapping(interpreted.get("nodes"))
    active_nodes = _sequence(nodes.get("active"))
    completed_nodes = [str(node) for node in _sequence(nodes.get("completed"))]
    terminal_nodes = [str(node) for node in _sequence(nodes.get("terminal"))]
    if active_nodes:
        lines.append("Active:")
        for node in active_nodes[:12]:
            lines.append(f"  -> {node}")
    if completed_nodes:
        sample = ", ".join(completed_nodes[:12])
        suffix = " ..." if len(completed_nodes) > 12 else ""
        lines.append(f"Completed: {sample}{suffix}")
    if terminal_nodes:
        sample = ", ".join(terminal_nodes[:12])
        suffix = " ..." if len(terminal_nodes) > 12 else ""
        lines.append(f"Terminal nodes: {sample}{suffix}")

    threads = _mapping(interpreted.get("threads"))
    if threads:
        lines.append("Threads:")
        for name in sorted(threads.keys(), key=str)[:12]:
            info = _mapping(threads.get(name))
            active = _joined(info.get("active"))
            completed = _joined(info.get("completed"))
            parts = []
            if active:
                parts.append("active: " + active)
            if completed:
                parts.append("completed: " + completed)
            if info.get("terminal"):
                parts.append("terminal")
            lines.append(f"  {render_game_label(str(name))}: {'; '.join(parts) if parts else 'idle'}")

    choices = interpreted.get("choices", {})
    if choices:
        lines.append("Choices:")
        rows = choices.items() if isinstance(choices, dict) else enumerate(_sequence(choices), 1)
        for k, v in rows:
            lines.append(f"  {render_game_label(str(k))}: {v}")

    stats = _mapping(interpreted.get("stats"))
    if stats:
        stat_parts = [f"{render_game_label(str(k))}={v}" for k, v in stats.items() if not str(k).startswith("_")]
        if stat_parts:
            lines.append(f"Stats: {', '.join(stat_parts)}")

    path = _joined(interpreted.get("path"), " → ")
    if path:
        lines.append(f"Path: {path}")

    available_next = _sequence(interpreted.get("available_next"))
    if available_next:
        lines.append("Available next:")
        for n in available_next:
            if isinstance(n, dict):
                label = n.get("label") or n.get("node") or "?"
                thread = n.get("thread")
                prefix = f"[{thread}] " if thread else ""
                lines.append(f"  -> {prefix}{label}")
                continue
            lines.append(f"  → {n}")

    completion = min(1.0, _fraction(interpreted.get("completion", 0)))
    if completion > 0:
        pct = int(completion * 100)
        bar = "#" * (pct // 5) + "." * (20 - pct // 5)
        lines.append(f"Completion: [{bar}] {pct}%")

    ending = interpreted.get("ending")
    if ending:
        lines.append(f"Ending: {_green(str(ending))}")

    terminal = interpreted.get("game_terminal", interpreted.get("terminal", False))
    if terminal:
        lines.append(_yellow("Game has ended."))

    if graph:
        rendered = _mapping(display_fields(result_data.get("graph", {})))
        graph_nodes = _mapping(rendered.get("nodes"))
        if graph_nodes.get("visited"):
            lines.append("")
            lines.append(_bold("Progress Graph:"))
            visited = {str(node) for node in _sequence(graph_nodes.get("visited"))}
            for node_info in (row for row in _sequence(rendered.get("available_next")) if isinstance(row, dict)):
                name = node_info.get("node", "?")
                label = node_info.get("label", name)
                marker = _green("✓") if node_info.get("visited") else _dim("○")
                lines.append(f"  {marker} {label}")
            if visited:
                lines.append(f"  Visited: {', '.join(sorted(visited))}")
    return lines


def _save_scan_text(result: dict) -> list[str]:
    from pathlib import Path
    from .save_scan import format_save_scan_results
    return [format_save_scan_results(Path(str(result.get("path", ""))), list(result.get("results") or ()),
                                     result.get("unreadable_folders"))]


def _save_scan_details(result: dict) -> list[str]:
    lines = []
    if result.get("path"):
        lines.append(("The path does not exist: {}" if result.get("error") == "path_not_found"
                      else "Path: {}").format(result["path"]))
    if result.get("incomplete"):
        lines.append("The scan is incomplete; no clean-save conclusion is available.")
    return lines


def _transcript_text(result: dict) -> list[str]:
    # The handler already rendered each line (game text guarded, vnflight's
    # own markers not); rendering again would mark vnflight's lines as game text.
    lines = [result["text"] if isinstance(result.get("text"), str) and result["text"] else "(empty transcript)"]
    if result.get("has_more_before") and result.get("first_cursor"):
        lines.append("Earlier entries: {}.".format(tool_ref("transcript", before=result["first_cursor"])))
    if result.get("last_cursor"):
        # The newest page names its cursor too: entries recorded later
        # continue from it (JSON always carried it).
        lines.append("{}: {}.".format("Later entries" if result.get("has_more_after") else "Entries recorded after these",
                                      tool_ref("transcript", after=result["last_cursor"])))
    return lines


def _inspect_text(result: dict) -> list[str]:
    body = _public_body(result)
    headline = "Inspect (diagnostic): game status {}".format(_scalar(body.pop("status", "unknown")))
    if body.get("slot_prefix"):
        headline += ", slot {}".format(body["slot_prefix"])
    return [headline + "."] + _body_lines(body)


def _command_text(result: dict) -> list[str]:
    name = result.get("command")
    message = result.get("message")
    headline = (render_game_text(message) if isinstance(message, str) and message
                else "Command {} confirmed.".format(_quoted(name)) if name else "Command confirmed.")
    body = _public_body(result)
    # A story-named key the story renderer cannot read (a mod's list of
    # lines) stays in the body instead of vanishing.
    for key in _STORY_KEYS:
        if result.get(key) and returned_story_text({key: result[key]}) == "":
            body[key] = result[key]
    return [headline] + (_body_lines(body) if body else [])


def _other_details(result: dict) -> list[str]:
    # A tool without its own text (an unknown or disabled name): every field.
    return _body_lines(_public_body(result, _BODY_SKIP | {"error", "reason", "retry_guidance"}))


def _sections_text(result: dict) -> list[str]:
    # The note on what later replies fold, the rows asked for, and why
    # their numbers are not usable yet when no table grants them.
    return ["\n\n".join(part for part in (result.get("note"), result.get("buttons"),
                                          result.get("binding_guidance"))
                        if isinstance(part, str) and part)]


def _info_text(result: dict) -> list[str]:
    # The blocks as the info tool rendered them.
    return [result["text"]] if isinstance(result.get("text"), str) else []


def _screenshot_text(result: dict) -> list[str]:
    # A screenshot is returned as an image; only a failure reaches text.
    return ["Screenshot captured."]


# Every non-story tool: (success lines, failure detail lines).
# Every non-story tool: (success lines, failure detail lines, the result keys
# the success lines render). Story the result carries follows the tool's own
# lines unless its key is consumed here, so nothing is shown twice.
TOOL_TEXT_RENDERERS: dict[str, tuple[Callable[[dict], list[str]], Callable[[dict], list[str]] | None,
                                     frozenset]] = {
    "save": (_save_text, _save_details, frozenset()),
    "saves": (_saves_text, None, frozenset({"text"})),
    "launch": (_launch_text, _launch_details, frozenset()),
    "stop": (_stop_text, _stop_details, frozenset()),
    "games": (_games_text, None, frozenset()),
    "set_profile": (profile_change_lines, _profile_details, frozenset()),
    "auto_skip": (_auto_skip_text, None, frozenset()),
    "set_format": (_set_format_text, None, frozenset()),
    "bridge_connect": (_bridge_connect_text, _bridge_connect_details, frozenset()),
    "progress": (_progress_text, None, frozenset()),
    "recover_transport": (_recover_transport_text, None, frozenset()),
    "save_scan": (_save_scan_text, _save_scan_details, frozenset()),
    "transcript": (_transcript_text, None, frozenset({"text"})),
    "inspect": (_inspect_text, None, frozenset()),
    "command": (_command_text, None, frozenset()),
    "screenshot": (_screenshot_text, None, frozenset()),
    "sections": (_sections_text, None, frozenset({"buttons", "binding_guidance"})),
    "info": (_info_text, None, frozenset({"text"})),
}




def returned_story_text(result: dict, consumed: frozenset = frozenset()) -> str:
    """The story a tool result carries, as the story renderer words it; empty when none.

    ``consumed`` names keys the tool's own lines already rendered.
    """
    story = {key: result[key] for key in _STORY_KEYS if result.get(key) and key not in consumed}
    if not story:
        return ""
    text = render_tool_result_text(story)
    return "" if text == _NO_EVENTS else text


def notice_text(result: dict, name: str = "") -> str:
    """The warning, anomaly and transport notices that lead a successful tool's text."""
    notices = {key: result[key] for key in _NOTICE_KEYS
               if result.get(key) and not (key == "transport" and name == "recover_transport")}
    if not notices:
        return ""
    text = render_tool_result_text(notices)
    return "" if text == _NO_EVENTS else text


def loaded_slot_line(result: dict, outcome: str | None = None) -> str:
    """'Loaded slot "x".' for an applied load (MCP and CLI); empty otherwise."""
    outcome = outcome or result.get("action_outcome") or action_outcome(result)
    slot = result.get("slot")
    return "Loaded slot {}.".format(_quoted(slot)) if outcome == "applied" and isinstance(slot, str) and slot else ""


def has_tool_text(name: str) -> bool:
    return name in STORY_TEXT_TOOLS or name in ACTION_TEXT_TOOLS or name in TOOL_TEXT_RENDERERS


# Raw commands the named tool answers (handle_command routes them there):
# their reply reads as that tool's, in text and JSON.
_RAW_COMMANDS_NAMED = frozenset({"rewind", "save", "load"})


def answering_tool(name: str, result: Any) -> str:
    """The tool whose wording renders this result: a raw ``command`` whose
    named tool answered it (a rewind and its landing) reads as that tool."""
    if name == "command" and isinstance(result, dict) and result.get("command") in _RAW_COMMANDS_NAMED:
        return result["command"]
    return name


def render_tool_text(name: str, result: Any, arguments: dict | None = None) -> str:
    """The readable text of one tool result (text and quiet formats).

    ``arguments`` are the call's own, which resume guidance repeats.
    """
    if not isinstance(result, dict):
        return render_game_text(str(result))
    if name in STORY_TEXT_TOOLS or name in ACTION_TEXT_TOOLS:
        text = render_tool_result_text(result)
        outcome = result.get("action_outcome") or action_outcome(result)
        if outcome != "applied":
            if text == _NO_EVENTS:
                # An admission refusal or bare receipt carries no error line.
                text = verdict_fallback(result) or text
            text = "\n\n".join([text] + _refusal_field_lines(result, text, name, arguments))
        # A refusal's own line says nothing ran; no outcome headline above it.
        message = result.get("message")
        if (name == "rewind" and outcome == "applied" and isinstance(message, str)
                and message.startswith("Rewound") and render_game_text(message) not in text):
            # How far the rewind went: the landing below, when this reply
            # carries it, shows where.
            text = "{}\n\n{}".format(render_game_text(message), text)
        if name == "load" and loaded_slot_line(result, outcome):
            # A bare load picks the newest quick save: name it.
            text = "{}\n\n{}".format(loaded_slot_line(result, outcome), text)
        if name in ACTION_TEXT_TOOLS and "wait" not in result and outcome != "refused":
            text = "Action outcome: {}.\n\n{}".format(outcome, text)
        return text
    success, details, consumed = TOOL_TEXT_RENDERERS.get(name, (None, _other_details, frozenset()))
    if success is None or not _succeeded(result):
        # The shared verdict wording: error, warning and recovery lines.
        text = render_tool_result_text(result)
        if text == _NO_EVENTS:
            text = verdict_fallback(result) or text
        extra = [line for line in (details(result) if details else ()) if line and line not in text]
        extra += _refusal_field_lines(result, "\n".join([text] + extra), name, arguments)
        return "\n\n".join([text] + (["\n".join(extra)] if extra else []))
    sections = [notice_text(result, name)]
    sections.append("\n".join(success(result)))
    # Never drop story the result carries: it follows the tool's own lines.
    sections.append(returned_story_text(result, consumed))
    return "\n\n".join(section for section in sections if section)


# Tools that stay JSON in text/quiet format on purpose (none). The contract
# below is quoted in the set_format tool description and the user docs; a
# test holds both to the MCP tool list and this tuple.
TEXT_FORMAT_EXCEPTIONS: tuple = ()
OUTPUT_FORMAT_CONTRACT = (
    "Every MCP tool returns text when the format is text or quiet, friendly JSON when it is "
    "json, and the unchanged JSON envelope when it is debug; screenshot returns an image in all formats; "
    "listed exceptions: {}.".format(", ".join(TEXT_FORMAT_EXCEPTIONS) or "none"))
