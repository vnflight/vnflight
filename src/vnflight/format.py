"""Event and state formatting for vnflight.

Transforms raw bridge events and state data into structured
intermediate formats, then renders them as text for different
consumers (CLI, MCP agents, dashboards).
"""

from __future__ import annotations

from .presentation import presentation_snapshot, copy_presentation, copy_visual_view, set_presentation, presentation_from_state, enrich_pending_auto_advancing
from .presentation import append_story_part, public_story_rows, story_section, continuation_text, auto_skipped_line, user_choice_line, stat_delta_line

import json
import platform
import re
import time
import sys
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from .lifecycle import (
    actions_are_disabled,
    classify_lifecycle,
    item_is_default_focus_chrome,
    item_is_disabled,
)
from .shim_schema import INPUT_OPERATION_FIELDS, CONTROL_DESCRIPTION_FIELDS
from .input_contract import input_request_finished, public_input_record
from .action_surface import selectable_row, surface_overlay_state
from .decision import decision_interactions, choice_surface_matches_request
from .target_matching import match_control_label
from .render_text import (display_number, label_row_lines, render_game_fields, render_game_label,
                          render_game_text, render_speaker, terminal_text)

_IS_WINDOWS = platform.system() == "Windows"

# The interface reading this process's text: "cli" (default) or "mcp". The
# MCP server sets it at startup so hints name only the syntax the agent has.
_TEXT_INTERFACE = ["cli"]


def set_text_interface(name: str) -> None:
    if name not in ("cli", "mcp"):
        raise ValueError("text interface must be 'cli' or 'mcp'")
    _TEXT_INTERFACE[0] = name


# MCP tools whose CLI command has another name. bridge_connect has no CLI
# twin: a CLI agent starts a bridge by launching the game.
_CLI_COMMAND_NAMES = {"input_text": "input", "recover_transport": "recover", "bridge_connect": "launch",
                      "transcript": "history"}
_CLI_DROPPED_ARGS = {"bridge_connect": {"start"}}
# MCP arguments the CLI takes positionally (in this order) or under another flag.
_CLI_POSITIONAL_ARGS = {"act": ("target",), "adjust": ("target", "value"), "drag": ("source",), "stop": ("game",),
                        "info": ("node",)}
_CLI_FLAG_NAMES = {"drag": {"target": "to"}}
# MCP arguments the CLI takes as a word and its value: `sections show "MAP"`.
_CLI_WORD_ARGS = {"sections": ("show", "open", "close")}


class Slot(str):
    """A value the agent fills in, such as ``<N>``: printed bare, never quoted."""
_CLI_VERBS = {"Read": "Run", "read": "run", "Check": "Run", "check": "run", "call plain": "run"}


def tool_ref(name: str, /, *args: Any, verb: str = "", phrase: bool = True, invocation: bool = False,
             **kwargs: Any) -> str:
    """Name a vnflight tool in the syntax of the interface reading the text.

    Guidance names tools only through this helper. MCP reads a call:
    ``wait()``, ``wait(action_nonce="abc")``, ``act(target="Ignore")``. The CLI reads
    its command: "the CLI `wait --action-nonce abc` command", or with
    ``phrase=False`` just "`act "Ignore"`", or with ``invocation=True`` the
    shell line that runs it. ``...`` stands for a value the agent supplies,
    and a ``Slot("<N>")`` for a named one. MCP argument names are the
    canonical ones; the CLI takes some positionally (``_CLI_POSITIONAL_ARGS``).
    A leading ``verb`` reads naturally in both: "Read state()" is "Run the
    CLI `state` command".
    """
    if _TEXT_INTERFACE[0] == "mcp":
        def mcp_value(value):
            if value is Ellipsis:
                return "..."
            if isinstance(value, bool):
                return "true" if value else "false"
            if isinstance(value, Slot):
                return str(value)
            # JSON values, as the call's arguments are sent.
            return json.dumps(value, ensure_ascii=False)
        rendered = [mcp_value(value) for value in args]
        rendered += ["{}={}".format(key, mcp_value(value)) for key, value in kwargs.items()
                     if value is not None]
        call = "{}({})".format(name, ", ".join(rendered))
        return verb + " " + call if verb else call
    positional = _CLI_POSITIONAL_ARGS.get(name, ())
    args += tuple(kwargs.pop(key) for key in positional if key in kwargs)
    parts = [_CLI_COMMAND_NAMES.get(name, name)]

    def option_like(value):
        # The parser reads a word starting with "-" as an option, quoted or not.
        return isinstance(value, str) and value.strip('"').startswith("-")
    positionals = ['"{}"'.format(value) if isinstance(value, str) and not isinstance(value, Slot) else str(value)
                   for value in args]
    late_positionals = any(option_like(value) for value in args)
    if not late_positionals:
        parts += positionals
    for key, value in kwargs.items():
        if key in _CLI_DROPPED_ARGS.get(name, ()):
            continue
        if key in _CLI_WORD_ARGS.get(name, ()):
            parts += [key, "SECTION" if value is Ellipsis else '"{}"'.format(value)]
            continue
        flag = "--" + _CLI_FLAG_NAMES.get(name, {}).get(key, key).replace("_", "-")
        if value is True:
            parts.append(flag)
        elif value is not False and value is not None:
            rendered = key.split("_")[-1].upper() if value is Ellipsis else str(value)
            # "--name=-x" keeps a value that starts with "-" the flag's own.
            parts += [flag + "=" + rendered] if option_like(rendered) else [flag, rendered]
    if late_positionals:
        # After "--" every word is positional, also one starting with "-".
        parts += ["--"] + positionals
    if invocation:
        from .lib import cli_command_hint
        return cli_command_hint() + " " + " ".join(parts)
    command = "`" + " ".join(parts) + "`"
    command = "the CLI {} command".format(command) if phrase else command
    return _CLI_VERBS.get(verb, verb) + " " + command if verb else command


def keep_reader_wording(row: dict) -> dict:
    """Keep the shim's guidance in this process's interface.

    The game process cannot know who reads it, so a shim field that names a
    host tool comes twice: ``error`` in MCP wording and ``error_cli`` in CLI
    wording. The CLI keeps the CLI text; either way the sibling is dropped,
    so no reader sees both.
    """
    cli = row.pop("error_cli", None)
    if _TEXT_INTERFACE[0] == "cli" and isinstance(cli, str) and isinstance(row.get("error"), str):
        row["error"] = cli
    return row


def names_tool(text: str, name: str) -> bool:
    """Does guidance text already name tool ``name``, with any arguments?"""
    if _TEXT_INTERFACE[0] == "mcp":
        return name + "(" in text
    return re.search(r"`{}[` ]".format(re.escape(_CLI_COMMAND_NAMES.get(name, name))), text) is not None


def _control_operation_metadata(*sources: dict | None) -> dict:
    """Preserve target and author metadata through every public projection."""
    return {key: source[key] for source in sources if source
            for key in INPUT_OPERATION_FIELDS | CONTROL_DESCRIPTION_FIELDS | {"is_selected"} if key in source}


def shown_control_descriptions(row: dict) -> dict:
    """The author text fields a row shows after its label, in display order.

    One rule for text and JSON: a description that repeats the label (or an
    earlier field) is not shown, so JSON leaves it out too.
    """
    def bare(value):
        # Ignore decorative bullets when a description repeats its label.
        return value.strip().lstrip("•·").strip() if isinstance(value, str) else value
    seen = {bare(row.get(key)) for key in ("label", "display_label", "annotation")}
    shown = {}
    for field in ("group_description", "description", "tooltip"):
        value = row.get(field)
        if isinstance(value, str) and value and bare(value) not in seen:
            shown[field] = value
            seen.add(bare(value))
    return shown


def _control_description_suffix(row: dict) -> str:
    """Render author text separately; it never changes the numbered label."""
    values = [render_game_label(value) for value in shown_control_descriptions(row).values()]
    selected = " (selected)" if row.get("is_selected") is True else ""
    return selected + (" — " + " — ".join(values) if values else "")


def control_display_lines(row: dict) -> list[str]:
    """The decorated lines text shows for a row, beyond its bare label.

    act accepts these as exact names (F-1: "STORAGE — Requisitions" is what
    the agent read): the description suffix, and an annotation in either
    form text prints it (" — note" for buttons, "  (note)" for choices).
    Each line also counts without the " (selected)" marker, which is the
    row's state, not its name ("LAB (current) — ARIA station").
    """
    label = render_game_label(row.get("display_label") or row.get("label") or "")
    suffixes = [_control_description_suffix(row)]
    if row.get("is_selected") is True:
        suffixes.append(_control_description_suffix(dict(row, is_selected=False)))
    note = row.get("annotation")
    note = render_game_label(note) if isinstance(note, str) and note else ""
    lines = []
    for suffix in suffixes:
        candidates = [label + suffix] if suffix else []
        if note:
            candidates += [label + " — " + note + suffix, label + "  (" + note + ")" + suffix]
        lines += [line for line in candidates if line not in lines]
    return lines


def choice_line_suffix(row: dict, key=None) -> str:
    """The decoration a numbered choice line shows after its label.

    The binding check rebuilds displayed lines with this same rule, so a
    decorated row (annotation, selected marker) is not mistaken for a
    different list than the one shown.
    """
    ann = row.get("annotation")
    shown = ann and (key is None or ann != str(key))
    return (f"  ({ann})" if shown else "") + _control_description_suffix(row)


def _auto_skipped_disabled_choices(event: dict) -> list[str]:
    """Optional completion information, never selectable choice rows."""
    labels = event.get("disabled_choices")
    if not isinstance(labels, list):
        return []
    return [label for label in labels if isinstance(label, str) and label]

# ---------------------------------------------------------------------------
# ANSI colour helpers
# ---------------------------------------------------------------------------


def _colour(text: str, code: str) -> str:
    """Wrap *text* in ANSI colour codes (no-op if stdout is not a TTY)."""
    if not hasattr(sys.stdout, "isatty") or not sys.stdout.isatty():
        return text
    if _IS_WINDOWS:
        # Enable ANSI on Windows 10+ by setting the console mode.
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            kernel32.SetConsoleMode(kernel32.GetStdHandle(-11), 7)
        except Exception:
            return text
    return f"\033[{code}m{text}\033[0m"


def _green(t: str) -> str:
    return _colour(t, "32")


def _yellow(t: str) -> str:
    return _colour(t, "33")


def _red(t: str) -> str:
    return _colour(t, "31")


def _cyan(t: str) -> str:
    return _colour(t, "36")


def _dim(t: str) -> str:
    return _colour(t, "2")


def _bold(t: str) -> str:
    return _colour(t, "1")


def _display_text(value: Any) -> str:
    """Wire text is already player-visible; interpolation belongs to the engine."""
    return str(value)


def _story_echo_key(value: Any) -> str:
    """Comparison key for 'this prompt repeats that story line'."""
    return " ".join(_display_text(value).split()).lower()


def _normalize_input_prompt(prompt: Any) -> str:
    """Normalize input prompt text for display."""
    return _display_text(prompt if prompt is not None else "Enter text")


# ---------------------------------------------------------------------------
# Wait result: raw events -> structured data
# ---------------------------------------------------------------------------

def _delivery_gap_text(event: dict) -> str:
    count = event.get("count", 1)
    count = count if type(count) is int and count > 0 else 1
    if event.get("reason") == "unserializable_payload":
        return f"[vnflight: transcript gap; {count} observation(s) could not be encoded for delivery.]"
    if event.get("reason") == "critical_queue_full":
        return (f"[vnflight: delivery gap; {count} lifecycle delivery attempt(s) could not be queued, "
                "including retries of the same report. "
                "Affected operations may have applied; inspect their state before repeating them.]")
    if event.get("reason") == "delivery_unconfirmed":
        return (f"[vnflight: transcript gap; delivery of {count} story line(s) could not be "
                "confirmed after repeated bridge server errors; those lines may be unavailable.]")
    reason = {"delivery_rejected": "bridge rejected delivery",
              "fast_skip": "game's fast skip passed them",
              "ordered_worker_error": "delivery worker could not process the observation",
              "queue_full": "story queue was full",
              "runtime_restart": "game restarted before they were delivered"}.get(
                  event.get("reason"), "delivery failed")
    return f"[vnflight: transcript gap; {count} story line(s) unavailable because the {reason}.]"


def _without_late(row: dict) -> dict:
    return {key: value for key, value in row.items() if key != "late_delivery"}


def _late_delivery_item(late_rows: list[dict]) -> dict | None:
    """Rows the bridge received after later rows from their source: told by
    the normal rules in one marked block, never as this result's own story
    or change. Inside the block they are in story order, as in transcript."""
    from .client import story_ordered
    late_rows = story_ordered(late_rows)
    told = _format_wait_text_core(build_wait_data([_without_late(row) for row in late_rows]))
    lines = [told[key] for key in ("text", "status")
             if isinstance(told.get(key), str) and told[key] != "(no new events)"]
    if not lines:
        return None
    after = ("after the game restarted"
             if all(row.get("late_delivery") == "restart" for row in late_rows)
             else "after a connection problem")
    first = late_rows[0]
    item = {"text": "\n".join([f"(arrived late {after}:)"] + lines),
            "reason": "late_delivery", "count": len(late_rows)}
    if isinstance(first.get("_source_id"), str) and type(first.get("_source_seq")) is int:
        item["_occurrence_id"] = f"late:{first['_source_id']}:{first['_source_seq']}"
    elif type(first.get("_seq")) is int:
        item["_bridge_seq"] = first["_seq"]
    return item


# Lifecycle facts and ending events, delivered as rows in story order.
LIFECYCLE_ROW_TYPES = frozenset({
    "game_resumed", "left_to_title", "gameplay_confirmed",
    "process_exiting", "process_gone", "reservation_ended",
})
ENDING_ROW_TYPE = "ending"


def _landing_line(line: dict) -> str:
    who = line.get('who') if isinstance(line.get('who'), str) and line.get('who') else None
    return '{}"{}"'.format(render_speaker(who) + ': ' if who else '', render_game_label(line['what']))


# The load notice; it ends with "]" or with the line the save opens on.
_LOAD_NOTICE = ('[Game loaded: the story above is from before the load and stays in {}; '
                'what follows is the loaded save.')


def _load_landing(event: dict) -> dict | None:
    """The line a load landed on ({who, what}), as its restored frame names it."""
    landed = event.get('landed_after')
    if isinstance(landed, dict) and isinstance(landed.get('what'), str) and landed['what']:
        return landed
    return None


def _load_landing_text(landed: dict, subject: str = 'It') -> str:
    # The restored frame's own line, re-shown by the engine: not new story,
    # so it is quoted here rather than delivered as a story row.
    return '{} opens on the line: {}]'.format(subject, _landing_line(landed))


def _merge_load_landing(story: list[dict], event: dict) -> dict | None:
    """Quote a load's landing (its load_ready row) in that load's notice.

    The notice row comes first, at the load's start; the landing arrives
    with the restored frame. When the notice is in the same read, its text
    gains the quote. Otherwise (a reader took the notice earlier) the
    landing is returned as its own short notice.
    """
    landed = _load_landing(event)
    if landed is None:
        return None
    restore_id = event.get('restore_id')
    for item in reversed(story):
        if (item.get('source') == 'timeline_boundary' and restore_id
                and item.get('_restore_id') == restore_id):
            if not item.get('_landed_line'):
                item['text'] = _LOAD_NOTICE.format(tool_ref('transcript')) + ' ' + _load_landing_text(landed)
                item['_landed_line'] = True
            return None
    return {'type': 'narration', 'source': 'timeline_boundary', '_landed_line': True,
            'text': '[' + _load_landing_text(landed, 'The loaded save')}


def _timeline_boundary_text(event: dict, *, adjacent_landing: str = "") -> str | None:
    """Wait and transcript readers see the same lifecycle and ending rows,
    rendered once. gameplay_confirmed is a consumer signal with no line."""
    etype = event.get('type')
    if etype == 'game_resumed':
        landed = event.get('landed_after')
        if event.get('reason') == 'rollback' and isinstance(landed, dict) and isinstance(landed.get('what'), str):
            # The shim names the row the restored step published (a say line,
            # a terminal row), or, on a step that showed only a decision, the
            # row before it; it names nothing when it cannot tell. Context
            # either side: the row shown before it, and the row that followed
            # it before the rewind (the next one the game shows).
            before, after = (landed.get(key) if isinstance(landed.get(key), dict)
                             and isinstance(landed[key].get('what'), str) else None
                             for key in ('before', 'after'))
            if before is None and after is None:
                if adjacent_landing:
                    return '[Game rolled back to the story line {}.]'.format(adjacent_landing)
                return '[Game rolled back; the last line shown where it landed: {}]'.format(_landing_line(landed))
            lines = ['[Game rolled back. The last lines shown, > where it landed{}:]'.format(
                '; the line after it was shown before the rewind' if after is not None else '')]
            if before is not None:
                lines.append('  ' + _landing_line(before))
            if adjacent_landing == "below":
                return '\n'.join(lines)  # The actual story row carries the marker and following quote.
            lines.append('> ' + ('(story line {})'.format(adjacent_landing) if adjacent_landing else _landing_line(landed)))
            if after is not None:
                lines.append('  ' + _landing_line(after))
            return '\n'.join(lines)
        return {
            # Every load keeps the earlier story in the transcript, a load
            # command included. The line the loaded save opens on comes with
            # its restored frame (load_ready), quoted where both are read.
            'load': _LOAD_NOTICE.format(tool_ref('transcript')) + ']',
            'rollback': '[Game rolled back: the following scene resumes an earlier point in the story.]',
        }.get(event.get('reason'))
    if etype == 'ending':
        if event.get('basis') == 'adapter':
            label = event.get('label') or event.get('node')
            return '[Ending reached{}.]'.format(': ' + render_game_label(label) if label else '')
        return '[Ending reached (inferred: the game returned to its title after play).]'
    if etype == 'left_to_title':
        if event.get('caused_by') == 'agent':
            return '[Returned to the title (your Main Menu action).]'
        return '[Returned to the title.]'
    if etype == 'process_exiting':
        return '[Game closing ({}).]'.format(render_game_label(event.get('reason') or 'exit'))
    if etype == 'process_gone':
        return '[Game process gone ({}).]'.format(render_game_label(event.get('reason') or 'exit'))
    if etype == 'reservation_ended':
        process = event.get('process') or 'unconfirmed'
        return ('[Reservation ended; game exit unconfirmed.]' if process == 'unconfirmed'
                else '[Reservation ended; game {}.]'.format(render_game_label(process)))
    return None


def _lifecycle_entry(event: dict) -> dict:
    """Public, per-result record of a delivered lifecycle or ending row."""
    entry = {key: event[key] for key in (
        "type", "reason", "basis", "node", "label", "caused_by", "process", "timeline_serial",
        "instance_id", "reset_generation")
        if event.get(key) is not None}
    if type(event.get("_seq")) is int:
        entry["seq"] = event["_seq"]
    return entry


def _append_story_occurrence(story: list[dict], item: dict, event: dict) -> None:
    """Apply only explicit native extension links, never textual overlap."""
    if event.get('_visual_content_tokens'):
        item['_visual_content_tokens'] = list(event['_visual_content_tokens'])
    story_id, parent = event.get("story_id"), event.get("extends")
    if story_id:
        item["_story_id"] = story_id
        item.setdefault("_occurrence_id", "story:" + story_id)
    if event.get("mode"):
        item["_mode"] = event["mode"]
    if "text_prefix" in event or "text_suffix" in event:
        item["_text_decoration"] = tuple(_display_text(event.get(key, ""))
                                         for key in ("text_prefix", "text_suffix"))
    if parent:
        item["_extends"] = parent
        if isinstance(event.get("append_text"), str):
            item["_append_text"] = _display_text(event["append_text"])
    append_story_part(story, item)


def _append_stat_delta_row(story: list[dict], deltas: list[dict],
                           occurrence_prefix: str | None, bridge_seq: Any) -> None:
    """Place one stats_update's numeric deltas where it happened.

    A human sees the HUD number change between two lines, so the change is
    told there. Changes with no story between them read as one change: they
    merge into the previous row, and a net zero leaves nothing to tell.
    """
    if not deltas:
        return
    previous = story[-1] if story and story[-1].get("type") == "stat_delta" else None
    if previous is None:
        row: dict[str, Any] = {"type": "stat_delta", "source": "stat_delta", "deltas": []}
        if occurrence_prefix:
            row["_occurrence_id"] = occurrence_prefix + ":stats"
        if type(bridge_seq) is int:
            row["_bridge_seq"] = bridge_seq
        story.append(row)
    else:
        row = previous
        if occurrence_prefix:
            row["_occurrence_ids"] = (
                row.get("_occurrence_ids")
                or ([row["_occurrence_id"]] if row.get("_occurrence_id") else [])
            ) + [occurrence_prefix + ":stats"]
    merged = {d["stat"]: d["delta"] for d in row["deltas"]}
    for d in deltas:
        merged[d["stat"]] = merged.get(d["stat"], 0) + d["delta"]
    row["deltas"] = [{"stat": name, "delta": delta} for name, delta in merged.items() if delta]
    if not row["deltas"]:
        story.pop()
        return
    row["text"] = stat_delta_line(row["deltas"], protect_text=False)


def build_wait_data(events: list[dict], pending: dict | None = None,
                    stream_closed: bool = False) -> dict:
    """Build structured wait data from raw bridge events.

    This is the canonical intermediate format -- formatters consume
    this to produce output for different targets.
    """
    if input_request_finished(pending, events):
        pending = None
    elif pending:
        pending = public_input_record(pending)
    story: list[dict] = []
    delivery_gaps: list[dict] = []
    status: dict[str, list] = {"stats": [], "auto_skipped": [], "resolved": []}
    buttons: list[dict] = []
    # Wording cannot distinguish a menu caption from genuine narration.
    # Retain story events; format_pending_text deduplicates only explicit
    # caption rows against story already rendered in the same response.
    inventory_events: list[dict] = []
    command_results: list[dict] = []
    control_notices: list[dict] = []
    endings: list[dict] = []
    lifecycle_rows: list[dict] = []

    landing_notices = []
    late_rows: list[dict] = []
    for ev in events:
        etype = ev.get("type", "")
        if ev.get("late_delivery") and etype != "delivery_gap":
            # Overtaken by later rows: told in its own block below, never as
            # this result's story or change; transcript has it in story order.
            late_rows.append(ev)
            continue
        if ev.get("replay") is True:
            pass  # a gallery replay is not the playthrough's history
        elif etype == ENDING_ROW_TYPE:
            endings.append(_lifecycle_entry(ev))
        elif etype in LIFECYCLE_ROW_TYPES:
            lifecycle_rows.append(_lifecycle_entry(ev))
        notice = _control_notice_text(ev)
        if notice:
            control_notices.append(dict(type=etype, text=notice,
                                        _bridge_seq=ev.get("_seq"),
                                        request_id=ev.get("request_id") or ev.get("new_req_id")))
        if etype == "command_result" and ev.get("late_command_result"):
            # Confirmation evidence travels with the row: a late hook success
            # proves submission only with an executed confirm click.
            command_results.append({key: ev[key] for key in (
                "command", "nonce", "success", "error", "reason", "slot", "name",
                "outcome_unconfirmed", "click_executed", "handled",
                "auto_confirm_skipped") if key in ev})
        source_id = ev.get("_source_id")
        source_seq = ev.get("_source_seq")
        bridge_seq = ev.get("_seq")
        occurrence_prefix = None
        if ev.get("event_gap") and isinstance(ev.get("_occurrence_id"), str):
            # A notice the client made names its own occurrence (client_notice).
            occurrence_prefix = ev["_occurrence_id"]
        elif type(source_seq) is int:
            occurrence_prefix = (
                f"source:{source_id}:{source_seq}"
                if isinstance(source_id, str) and source_id
                else f"source:{source_seq}"
            )
        elif type(bridge_seq) is int:
            occurrence_prefix = f"bridge:{bridge_seq}"

        boundary = _timeline_boundary_text(ev)
        if boundary:
            item = {"type": "narration", "source": "timeline_boundary",
                    "text": boundary}
            if isinstance(ev.get("landed_after"), dict):
                item["_landed_line"] = True
                if ev.get("reason") == "rollback":
                    landing_notices.append((len(story), item, ev))
            if etype == "game_resumed" and ev.get("reason") == "load" and ev.get("restore_id"):
                item["_restore_id"] = ev["restore_id"]  # Its load_ready row adds the landing.
            if occurrence_prefix:
                item["_occurrence_id"] = occurrence_prefix + ":" + str(ev.get('reason') or etype)
            if type(bridge_seq) is int:
                item["_bridge_seq"] = bridge_seq
            if type(ev.get("timeline_serial")) is int:
                # The timeline this notice starts: images captured in it
                # come after the notice (visual_history).
                item["_timeline_serial"] = ev["timeline_serial"]
            story.append(item)
        elif etype == "load_ready":
            item = _merge_load_landing(story, ev)
            if item is not None:
                if occurrence_prefix:
                    item["_occurrence_id"] = occurrence_prefix + ":landing"
                if type(bridge_seq) is int:
                    item["_bridge_seq"] = bridge_seq
                story.append(item)
        elif etype == "delivery_gap":
            item = {"text": _delivery_gap_text(ev), "reason": ev.get("reason"),
                    "count": ev.get("count", 1)}
            if occurrence_prefix:
                item["_occurrence_id"] = occurrence_prefix
            if type(bridge_seq) is int:
                item["_bridge_seq"] = bridge_seq
            delivery_gaps.append(item)
        elif etype == "dialogue":
            who = ev.get("character") or ev.get("who") or "Narrator"
            text = _display_text(ev.get("text") or ev.get("what", ""))
            user = ev.get("user_initiated", False)
            item = {"type": "dialogue", "character": who, "text": text,
                    **({"user": True} if user else {})}
            delivery_id = ev.get("overlay_delivery_id")
            if type(delivery_id) is int:
                item["overlay_delivery_id"] = delivery_id
                item["passive_overlay_snapshot"] = True
                item["_occurrence_id"] = f"overlay:{delivery_id}"
            if occurrence_prefix:
                item.setdefault("_occurrence_id", occurrence_prefix)
            if type(bridge_seq) is int:
                item["_bridge_seq"] = bridge_seq
            _append_story_occurrence(story, item, ev)

        elif etype in ("narration", "text_overlay", "notification"):
            text = _display_text(ev.get("text", ""))
            if text.strip():
                item = {"type": "narration", "text": text}
                if etype == "notification":
                    item.update(source="notification", text="[Notification] " + text)
                elif etype == "text_overlay" or ev.get("source") in ("adapter", "vnflight"):
                    item["_non_story_feedback"] = True
                delivery_id = ev.get("overlay_delivery_id")
                if type(delivery_id) is int:
                    item["overlay_delivery_id"] = delivery_id
                    item["passive_overlay_snapshot"] = True
                    item["_occurrence_id"] = f"overlay:{delivery_id}"
                if occurrence_prefix:
                    item.setdefault("_occurrence_id", occurrence_prefix)
                if type(bridge_seq) is int:
                    item["_bridge_seq"] = bridge_seq
                _append_story_occurrence(story, item, ev)

        elif etype == "stats_update":
            if ev.get("post_terminal"):
                # Ren'Py reset its store on the return to the menu: every
                # stat "changed" back to its default.  The bridge tagged the
                # event; rendering the phantom deltas reads as an unearned
                # end-of-run reset (the same false report the game_state
                # freeze exists to prevent).
                continue
            changed = ev.get("changed", {})
            previous = ev.get("previous", {})
            removed = set(ev.get("removed") or [])
            full_stats = ev.get("stats")
            if (
                isinstance(full_stats, dict)
                and full_stats.get("_suppress_brief")
            ):
                # A game can retire its compact progress surface at a story
                # boundary. Suppress only keys removed by that teardown;
                # semantic Act 3 evidence/resource changes remain visible.
                teardown_names = removed | {
                    key for key in changed if key not in full_stats
                }
                changed = {
                    key: value for key, value in changed.items()
                    if key not in teardown_names
                }
                previous = {
                    key: value for key, value in previous.items()
                    if key in changed
                }
                removed = set()
                if not changed:
                    continue
            event_deltas: list[dict] = []
            for k, v in changed.items():
                if k.startswith("_"):
                    continue
                entry: dict[str, Any] = {"stat": k, "value": v}
                if (
                    k in removed
                    or (isinstance(full_stats, dict) and k not in full_stats)
                    or (
                        not isinstance(full_stats, dict)
                        and k in previous
                        and previous[k] is not None
                        and v is None
                    )
                ):
                    # Null is a valid stat value. Explicit removal provenance
                    # (or absence from the accompanying full map) is what
                    # distinguishes a deleted key.
                    entry["delta"] = "removed"
                elif k in previous:
                    old = previous[k]
                    if not isinstance(v, bool) and not isinstance(old, bool):
                        try:
                            entry["delta"] = v - old
                        except (TypeError, ValueError):
                            pass
                status["stats"].append(entry)
                delta = entry.get("delta")
                if isinstance(delta, (int, float)) and not isinstance(delta, bool) and delta:
                    event_deltas.append({"stat": k, "delta": delta})
            _append_stat_delta_row(story, event_deltas, occurrence_prefix, bridge_seq)

        elif etype == "auto_skipped":
            label = ev.get("label", ev.get("text", ""))
            if label:
                status["auto_skipped"].append(label)
                # Told where it happened: after the narration that led to it
                # and before the reply (agents read the answer first).
                item = {"type": "narration", "source": "auto_skipped", "label": label,
                        "text": auto_skipped_line(label, protect_text=False)}
                if occurrence_prefix:
                    item["_occurrence_id"] = occurrence_prefix + ":auto_skipped"
                if type(bridge_seq) is int:
                    item["_bridge_seq"] = bridge_seq
                story.append(item)
                disabled = _auto_skipped_disabled_choices(ev)
                if disabled:
                    status.setdefault("auto_skipped_details", []).append({
                        "label": label, "disabled_choices": disabled,
                    })

        elif etype in ("request_resolved", "user_choice"):
            if etype == "user_choice":
                chosen, by = ev.get("label", ""), "user"
            else:
                chosen = ev.get("value") or ev.get("chosen_label") or ev.get("label", ev.get("choice", ""))
                by = ev.get("by", "agent")
            if chosen and chosen != "__aborted__":
                # __aborted__ is the engine's flow change, not a pick; text
                # never told it, and JSON must not either.
                status["resolved"].append({"label": chosen, "by": by})
            if chosen and by == "user":
                # A human pick renders where it happened, before its own
                # consequences, as the transcript shows it.
                item = {"type": "narration", "source": "user_choice", "label": chosen,
                        "text": user_choice_line(chosen, protect_text=False)}
                if occurrence_prefix:
                    item["_occurrence_id"] = occurrence_prefix + ":user_choice"
                if type(bridge_seq) is int:
                    item["_bridge_seq"] = bridge_seq
                story.append(item)

        elif etype == "choice_resolved" and ev.get("resolved_by") == "other":
            # A timer, HUD control or game code ended the menu.
            status["resolved"].append({"label": "", "by": "other"})

        elif etype == "anomaly":
            kind = ev.get("kind", "unknown")
            details = ev.get("details")
            if not isinstance(details, dict):
                details = {}
            msg = ev.get("message", details.get("message", ""))
            # Anomalies go to status, not story — they're diagnostic noise.
            status.setdefault("anomalies", []).append("%s: %s" % (kind, msg))

        elif etype == "screen_text":
            # Modal screen text (dialog/confirm popups) — surface as narration.
            delivery_ids = ev.get("overlay_delivery_ids") or []
            for index, t in enumerate(ev.get("texts", [])):
                t = _display_text(t).strip()
                if t:
                    item = {"type": "narration", "text": t,
                            "source": "screen_text"}
                    if ev.get('_visual_content_tokens'):
                        item['_visual_content_tokens'] = list(ev['_visual_content_tokens'])
                    if ev.get("screens"):
                        item["_screen_tags"] = list(ev["screens"])
                    if ev.get("passive_overlay_snapshot"):
                        item["passive_overlay_snapshot"] = True
                    if index < len(delivery_ids):
                        item["overlay_delivery_id"] = delivery_ids[index]
                        item["_occurrence_id"] = (
                            f"overlay:{delivery_ids[index]}")
                    elif occurrence_prefix:
                        item["_occurrence_id"] = (
                            f"{occurrence_prefix}:row:{index}")
                    if type(bridge_seq) is int:
                        item["_bridge_seq"] = bridge_seq
                    story.append(item)

        elif etype == "inventory_update":
            if not ev.get("post_terminal"):
                inventory_events.append(ev)

    # A single wait can contain several updates for the same stat.  Report the
    # final value and net numeric delta once; rendering every intermediate
    # sample makes ordinary progress look like duplicated state.
    if status["stats"]:
        coalesced: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for entry in status["stats"]:
            name = entry["stat"]
            if name not in coalesced:
                coalesced[name] = dict(entry)
                order.append(name)
                continue
            merged = coalesced[name]
            merged["value"] = entry.get("value")
            old_delta = merged.get("delta")
            new_delta = entry.get("delta")
            if (
                isinstance(old_delta, (int, float))
                and isinstance(new_delta, (int, float))
            ):
                merged["delta"] = old_delta + new_delta
            elif new_delta == "removed":
                merged["delta"] = new_delta
            else:
                # A missing original baseline or a re-add/retype breaks the
                # numeric chain. Later samples cannot establish a net delta
                # from the start of this wait.
                merged.pop("delta", None)
        status["stats"] = [coalesced[name] for name in order]

    if inventory_events:
        status["inventory"] = _inventory_status_labels(inventory_events)
        if _inventory_unchanged_snapshot(inventory_events):
            status["inventory_current"] = True

    # Strip empty status sections.
    status = {k: v for k, v in status.items() if v}
    if "inventory" not in status:
        # A flag about an empty snapshot is no output: as the only key it read
        # as an unread delta and refused the next act (gate q, 6.99 quit).
        status.pop("inventory_current", None)

    late_item = _late_delivery_item(late_rows) if late_rows else None
    if late_item:
        delivery_gaps.append(late_item)

    # Keep every delivered occurrence. Shorten only the notice that would
    # quote the same speaker and line directly beside the actual story.
    def quotes(row, line):
        return (isinstance(line, dict) and row.get("type") in ("dialogue", "narration")
                # Passive terminal rows survive the modal screen-text filter.
                and (not row.get("source") or row.get("passive_overlay_snapshot"))
                and row.get("text") == line.get("what")
                and (row.get("character") or None) == (line.get("who") or None))

    for index, item, event in landing_notices:
        if index >= len(story) or story[index] is not item:
            continue
        landed = event["landed_after"]
        # The last unread line before a rewind can also be the notice's
        # optional following line. Keep the actual occurrence in order.
        if index and quotes(story[index - 1], landed.get("after")):
            event = dict(event, landed_after=dict(landed, after=None))
            item["text"] = _timeline_boundary_text(event)
        for neighbor, direction in ((index + 1, "below"), (index - 1, "above")):
            if not 0 <= neighbor < len(story):
                continue
            if quotes(story[neighbor], landed):
                item["text"] = _timeline_boundary_text(event, adjacent_landing=direction)
                after = event["landed_after"].get("after")
                following = isinstance(after, dict) and isinstance(after.get("what"), str)
                if direction == "below" and (following or isinstance(landed.get("before"), dict)
                                             and isinstance(landed["before"].get("what"), str)):
                    # Keep this row's occurrence, speaker and pictures. An
                    # empty following quote still marks the landing itself.
                    row = story[neighbor]
                    row["_rollback_following"] = _landing_line(after) if following else ""
                    # Composition rebuilds extended lines from their atoms.
                    if row.get("_story_parts"):
                        row["_story_parts"][-1]["_rollback_following"] = row["_rollback_following"]
                break
    out: dict[str, Any] = {"story": story}
    if command_results:
        out["command_results"] = command_results
    if control_notices:
        out["control_notices"] = control_notices
    if delivery_gaps:
        out["delivery_gaps"] = delivery_gaps
    if status:
        out["status"] = status
    if pending:
        out["pending"] = _build_pending(pending)
        out["_pending_raw"] = pending
    if buttons:
        out["buttons"] = buttons
    if endings:
        out["endings"] = endings
    if lifecycle_rows:
        out["lifecycle"] = lifecycle_rows
    if stream_closed:
        out["stream_closed"] = True
    if not out.get("story") and not out.get("pending") and not out.get("buttons"):
        pass  # Empty result -- caller decides what to show.
    return out


def choice_label_for_display(label: Any) -> str:
    """One presentation boundary for selectable choices, including blank rows."""
    text = str(label or "")
    # A label of only invisible characters displays as nothing.
    from .render_text import displays_nothing
    return "[unlabelled choice]" if displays_nothing(text) else text


def _build_pending(raw: dict) -> dict:
    """Convert raw pending request to structured format."""
    ptype = raw.get("type", "")
    if ptype in ("choice_request", "choices"):
        choices = raw.get("choices") or []
        full_items = raw.get("full_items") or []
        pending_choices = []
        # Build choice ID lookup from choices list (may have {id, label}
        # dicts set by the augmenter pipeline). Key by the ENABLED-choice
        # ordinal — the same basis as choice_idx below — so a disabled or
        # caption row in `choices` (synthesized pendings where
        # choices == full_items) can't shift ids onto the wrong option.
        choice_ids: dict[int, str] = {}
        _cid_ordinal = 0
        for ch in choices:
            if isinstance(ch, dict):
                if _is_suppressed_pending_choice(ch):
                    continue
                if item_is_disabled(ch) or ch.get("is_caption"):
                    continue
                _cid_ordinal += 1
                if ch.get("id"):
                    choice_ids[_cid_ordinal] = str(ch["id"])
            else:
                _cid_ordinal += 1  # plain string = enabled choice
        # Use full_items when available — it includes disabled/caption
        # entries that choices list may omit.
        source = full_items if full_items else choices
        for i, item in enumerate(source):
            if _is_suppressed_pending_choice(item):
                continue
            if isinstance(item, dict):
                label = item.get("label", str(item))
                is_disabled = item_is_disabled(item)
                is_caption = item.get("is_caption", False)
                annotation = item.get("annotation")
            else:
                # Simple string from choices list.
                label = str(item)
                is_disabled = False
                is_caption = False
                annotation = None
            # Skip disabled entries whose label is empty or only the
            # literal "(disabled)" — they carry no info. A disabled flag
            # comes from the shim or an adapter, never from the label.
            _stripped = (label or "").strip()
            if is_disabled and (not _stripped or _stripped == "(disabled)"):
                continue
            entry: dict[str, Any] = {"label": label if is_caption else choice_label_for_display(label)}
            if isinstance(item, dict):
                entry.update(_control_operation_metadata(item))
            # Captions are menu prompt text, not selectable options — the
            # shim excludes them from its enabled-only numeric map, so they
            # must not consume an agent-visible number here either (doing so
            # shifted every following choice/button off by one).
            entry["disabled"] = bool(is_disabled)
            if is_caption:
                entry["caption"] = True
            if annotation:
                entry["annotation"] = annotation
            pending_choices.append(entry)
        pending_choices = _number_control_rows((row, not row.get("caption")) for row in pending_choices)
        choice_idx = sum(row["index"] is not None for row in pending_choices)
        for row in pending_choices:
            cid = choice_ids.get(row["index"])
            if cid:
                row["id"] = cid
        result = {"type": "choice", "id": raw.get("id", ""),
                  "choices": pending_choices}
        interactions = raw.get("interactions")
        if isinstance(interactions, list):
            promoted_actions = _promoted_actions_from_interactions(
                interactions
            )
            interaction_actions = _interaction_actions_from_interactions(
                interactions,
                display_index_offset=choice_idx,
                extra_categories=raw.get("button_categories"),
            )
        else:
            promoted_actions = _promoted_actions_from_buttons(
                raw.get("promoted_buttons") or []
            )
            interaction_actions = []
        promoted_ids = {
            action.get("id")
            for action in promoted_actions
            if action.get("id") is not None
        }
        promoted_labels = {
            str(action.get("label") or "").strip()
            for action in promoted_actions
            if str(action.get("label") or "").strip()
        }
        for action in interaction_actions:
            action_id = action.get("id")
            label = str(action.get("label") or "").strip()
            if (
                (action_id is not None and action_id in promoted_ids)
                or (action_id is None and label in promoted_labels)
            ):
                continue
            if _repeats_pending_choice(action, pending_choices, enabled_rows=False):
                continue
            promoted_actions.append(action)
        if promoted_actions:
            result["actions"] = promoted_actions
        # Carry game-registered category metadata (headers / compact flags)
        # so the pending renderer can group trailing non-choice actions under
        # their category header the same way state()'s screen rendering does.
        button_categories = raw.get("button_categories")
        if isinstance(button_categories, dict) and button_categories:
            result["_button_categories"] = button_categories
        # Tag auto-advancing choices so agents know not to act.
        # The shim is authoritative here; a single visible choice can still
        # require manual action when auto-skip is paused or blocked.
        if raw.get("_auto_advancing"):
            result["auto_advancing"] = True
        return result
    elif ptype == "input_request":
        raw = public_input_record(raw)
        # Only the game's default is a default: text typed into the field is
        # not one. A numeric 0 is a real default.
        default = raw.get("default")
        if default is None:
            default = ""
        result = {"type": "input", "id": raw.get("id", ""),
                "prompt": _normalize_input_prompt(raw.get("prompt", "Enter text")),
                "default": default, "masked": raw.get("masked") is True}
        if raw.get("prompt_unverified") is True:
            result["prompt_unverified"] = True
        return result
    return {"type": ptype}


def _without_disabled_marker(label: Any) -> str:
    """A label without its trailing "(disabled)" marker (game- or ours)."""
    text = str(label or "").rstrip()
    if text.endswith("(disabled)"):
        text = text[:-len("(disabled)")].rstrip()
    return text


def _repeats_pending_choice(row: dict, pending_choices: list, *, enabled_rows: bool = True) -> bool:
    """A choices-category button that is one of the menu's own rows.

    A call-screen Return() button repeats its enabled, numbered choice; a
    disabled hint button (Roadwarden's greyed NVL row) repeats a disabled
    menu row and was listed again under a second CHOICE REQUIRED header
    A same-label button in another category is a real action, and
    a button matching a disabled row stays unless it is disabled too.
    """
    if (row.get("_category") or row.get("category")) != "choices":
        return False
    exact = str(row.get("label") or "").strip()
    unmarked = _without_disabled_marker(_button_display_label(row) or row.get("label")).strip()
    disabled = item_is_disabled(row)
    for choice in pending_choices or ():
        if not isinstance(choice, dict) or choice.get("caption"):
            continue
        if choice.get("disabled"):
            if disabled and unmarked and _without_disabled_marker(choice.get("label")).strip() == unmarked:
                return True
        elif (enabled_rows and exact and choice.get("index") is not None
              and str(choice.get("label") or "").strip() == exact):
            return True
    return False


def _promoted_actions_from_interactions(interactions: list) -> list[dict]:
    actions = []
    for interaction in interactions or []:
        if not isinstance(interaction, dict) or not interaction.get("promoted"):
            continue
        if _is_suppressed_pending_action(interaction):
            continue
        if item_is_default_focus_chrome(interaction):
            continue
        if item_is_disabled(interaction):
            continue
        label = _button_display_label(interaction)
        if not str(label).strip():
            continue
        action: dict[str, Any] = {"label": label}
        action.update(_control_operation_metadata(interaction))
        if interaction.get("annotation"):
            action["annotation"] = interaction["annotation"]
        if interaction.get("id") is not None:
            action["id"] = interaction["id"]
        actions.append(action)
    return actions


def _promoted_actions_from_buttons(buttons: list) -> list[dict]:
    actions = []
    for button in buttons or []:
        if not isinstance(button, dict):
            continue
        if _is_suppressed_pending_action(button):
            continue
        if item_is_default_focus_chrome(button):
            continue
        if item_is_disabled(button):
            continue
        label = _button_display_label(button)
        if not str(label).strip():
            continue
        action: dict[str, Any] = {"label": label}
        action.update(_control_operation_metadata(button))
        if button.get("annotation"):
            action["annotation"] = button["annotation"]
        if button.get("id") is not None:
            action["id"] = button["id"]
        actions.append(action)
    return actions


def _stat_value_text(value) -> str:
    """A stat's value: numbers without exponent form, text as game text."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return display_number(value)
    return render_game_label(value)


def _no_enabled_choices_guidance(categories) -> str:
    """Point at the shown controls; mention load/rollback only when none exist.

    *categories* are the display categories of the enabled controls shown
    (None for an uncategorized story control).
    """
    if list(categories):
        # The shown controls speak for themselves (driver view, Nov 2 2026);
        # "dead end" on such screens alarmed agents in testing.
        return ""
    return ("No enabled choices are currently available. Use {} or {} if this is a dead end.".format(
        tool_ref("load", phrase=False), tool_ref("rewind", phrase=False)))


def _is_suppressed_pending_action(item: dict) -> bool:
    """Return True when a mod marked an auxiliary pending action as stale."""
    return bool(
        item.get("_suppress_pending_action")
        or item.get("suppress_pending_action")
    )


def _is_suppressed_pending_choice(item: Any) -> bool:
    """Return True when a mod marked a choice as a non-actionable container."""
    return isinstance(item, dict) and bool(
        item.get("_suppress_pending_choice")
        or item.get("suppress_pending_choice")
    )


def _screen_return_button_row(interaction: dict) -> dict:
    """A screen's own Return(value) button beside a menu (a HUD "Inventory").

    The shim types it ``choice``, but it is not one of the menu's rows; it
    stays live while the menu waits. Full state lists it under
    OTHER, so it keeps that category here and the same number.
    """
    if (interaction.get("type") == "choice" and interaction.get("source") == "button"
            and not interaction.get("category")):
        return dict(interaction, category="other")
    return interaction


def _interaction_actions_from_interactions(
    interactions: list,
    *,
    display_index_offset: int = 0,
    extra_categories: dict[str, dict] | None = None,
) -> list[dict]:
    """Return non-choice visible interactions as agent-facing actions.

    Disabled non-choice interactions are kept (tagged disabled) so the
    pending renderer can show them grouped under their category header the
    same way state() does (e.g. a quick-menu "Wait (disabled)").  They are
    never counted as actionable — see _has_actionable_wait_pending, which
    guards on item_is_disabled.
    """
    non_choice = [
        _screen_return_button_row(interaction)
        for interaction in interactions or []
        if (
            isinstance(interaction, dict)
            and (interaction.get("type") != "choice"
                 or not _interaction_is_story_choice_candidate(interaction))
            and not interaction.get("promoted")
            and not interaction.get("hidden")
            and not item_is_default_focus_chrome(interaction)
        )
    ]
    if not non_choice:
        return []
    buckets = _with_interaction_display_indices(non_choice, extra_categories)
    buckets = _apply_display_index_offset(buckets, display_index_offset)
    actions: list[dict] = []
    for category in _ordered_categories(buckets.keys(), extra_categories):
        if category == "info":
            continue
        for interaction in buckets.get(category) or []:
            label = (
                interaction.get("display_label")
                or interaction.get("label")
                or ""
            )
            if not str(label).strip():
                continue
            action: dict[str, Any] = {
                "label": label,
                "type": interaction.get("type", "other"),
                "category": category,
            }
            action.update(_control_operation_metadata(interaction))
            if interaction.get("display_index") is not None:
                action["index"] = interaction["display_index"]
            if interaction.get("id") is not None:
                action["id"] = interaction["id"]
            if interaction.get("annotation"):
                action["annotation"] = interaction["annotation"]
            if item_is_disabled(interaction):
                action["disabled"] = True
            actions.append(action)
    return actions


def _interaction_is_story_choice_candidate(itr: dict) -> bool:
    """Return True for story choices, not modal/menu buttons shaped as choices."""
    if not isinstance(itr, dict):
        return False
    if itr.get("source") == "choice":
        return True
    if itr.get("type") != "choice":
        return False
    category = str(itr.get("category") or "")
    if category == "choices":
        return True
    action_names = set(
        itr.get("action_names")
        or itr.get("actions")
        or itr.get("action_strs")
        or []
    )
    if "ChoiceReturn" in action_names:
        screen = str(itr.get("screen") or "")
        iid = str(itr.get("id") or "")
        return screen not in {"menu", "quick_menu"} and not iid.startswith((
            "menu:",
            "quick_menu:",
        ))
    # Legacy game_state snapshots may only expose type=choice for live
    # story choices.  Explicit button-sourced choices are screen actions
    # unless they met one of the story-choice checks above.
    return itr.get("source") != "button"


def pending_interaction_label(interaction: dict) -> str:
    """Match the label shown by a pending choice, including focus-list cleanup."""
    label = (_button_display_label(interaction)
             if interaction.get("source") in ("button", "screen")
             else interaction.get("display_label"))
    return choice_label_for_display(label)


def _pending_choice_id(interaction: dict):
    """Focus-list ids are private resolver keys. Never show them as numbers."""
    identity = interaction.get("id")
    if interaction.get("source") == "button" and str(identity).startswith("_focus_list:"):
        return None
    return identity


def _pending_from_choice_interactions(interactions: list[dict]) -> dict | None:
    """Build a choice pending block from live story-choice interactions."""
    items = []
    for itr in _normalize_interaction_disabled(interactions or []):
        if not _interaction_is_story_choice_candidate(itr):
            continue
        label = _button_display_label(itr)
        if not label:
            continue
        item: dict[str, Any] = {
            "label": label,
            "is_caption": bool(itr.get("caption")),
            "is_disabled": bool(
                itr.get("disabled") and not itr.get("caption")
            ),
        }
        item.update(_control_operation_metadata(itr))
        if itr.get("annotation"):
            item["annotation"] = itr["annotation"]
        interaction_id = _pending_choice_id(itr)
        if interaction_id is not None:
            item["id"] = interaction_id
        items.append(item)
    if not items:
        return None
    return {
        "type": "choice_request",
        "id": "",
        "choices": items,
        "full_items": items,
    }


def _button_category_value(
    btn: dict,
    interaction: dict | None = None,
) -> Any:
    """Return private or public button category metadata."""
    explicit = (
        btn.get("_category")
        or btn.get("category")
        or (interaction.get("category") if interaction else None)
    )
    if explicit:
        return explicit
    # The shim typed the matching interaction (its categorizer sees the
    # actions; the state button entry does not).  Navigation chrome such
    # as a quick menu's FileLoad ("Q.Load") must not fall through to a
    # numbered OTHER entry on every read.
    if interaction and interaction.get("type") == "nav":
        return "navigation"
    # A NullAction status row ("Gold: 50") is information, as in poll; the
    # state entry drops the action names the fallback categorizer needs.
    if interaction and interaction.get("type") == "info":
        return "info"
    return None


def _button_display_label(btn: dict) -> str:
    """Return a cleaned display label for scraped screen buttons."""
    label = str(btn.get("label") or btn.get("display_label") or "").strip()
    if str(btn.get("screen") or "") == "_focus_list":
        while label.startswith("\u2022"):
            label = label[1:].strip()
    return label


def _mark_disabled(label: str) -> str:
    """Append the ``(disabled)`` marker unless the label already ends
    with one \u2014 Roadwarden's own unavailable options carry a game-side
    "(disabled)" suffix, and the doubled marker ("... (disabled)
    (disabled)") read as a render glitch in agent output."""
    if label.rstrip().endswith("(disabled)"):
        return label
    return f"{label} (disabled)"


def _is_pending_input_prompt_echo(text: Any, pending: dict | None) -> bool:
    """Return True when screen text duplicates the active input prompt."""
    if not pending or pending.get("type") not in ("input", "input_request"):
        return False
    prompt = _normalize_input_prompt(pending.get("prompt"))
    return _display_text(text).strip() == prompt.strip()


# ---------------------------------------------------------------------------
# Text formatting (for agents and CLI)
# ---------------------------------------------------------------------------

# Row types whose rendering wait already decides (build_wait_data or the
# composed wait). Any other type is unknown here and counts as visible.
_RENDER_DECIDED_ROW_TYPES = frozenset({
    "narration", "dialogue", "auto_skipped", "screen_text", "text_overlay", "notification",
    "stats_update", "inventory_update", "delivery_gap", "anomaly", "command_result",
    "choice_resolved", "request_resolved", "user_choice", ENDING_ROW_TYPE,
    "screen_content", "choice_request", "input_request",
    "game_state", "screenshot", "mod_loaded", "context", "pause",
    "nvl_clear", "nvl_show", "nvl_hide", "observation_started", "observation_progress",
    "scene", "show", "hide", "game_started", "progress_change",
    "choice_withdrawn", "input_resolved", "input_blocked",
}) | LIFECYCLE_ROW_TYPES


# Delivery data beside the rendered lines, not lines the reader sees.
_RENDER_DATA_KEYS = frozenset({"controls", "lifecycle", "endings", "command_results", "delivery_gaps"})


def row_rendered_for_reader(event) -> bool:
    """True when wait would show this undelivered row to the reader.

    The one rule for whether a row must be read before a later decision:
    decided by rendering the row exactly as wait does, so it cannot drift
    from the formatter (a delivery gap's note counts; a stats baseline
    without changes, rendered as nothing, does not). Passive overlay text
    arrives as screen_content and is told by the composed wait. Decisions
    are fenced by their callers. Unknown row types count as visible.
    """
    if not isinstance(event, dict):
        return True
    etype = event.get("type")
    if etype == "screen_content":
        return bool(event.get("passive_overlay_delta"))
    if etype in ("choice_request", "input_request"):
        return False
    try:
        out = format_wait_text(build_wait_data([dict(event)], None, False), fmt="text")
    except Exception:
        return True
    if any(value and not (key == "text" and value == "(no new events)")
           for key, value in out.items()
           if not key.startswith("_") and key not in _RENDER_DATA_KEYS):
        return True
    return etype not in _RENDER_DECIDED_ROW_TYPES


def _without_prompt_echo(data):
    """A called page can publish both its expansion and the full page.

    Prefer the page (heading first) for a trailing delta from that same
    prompt. Leave earlier story, other screens and passive deliveries alone.
    """
    story = data.get("story") or []
    texts = data.get("_screen_texts")
    if not story or not texts or story[-1].get("source") != "screen_text":
        return story
    owners = data.get("_screen_text_owners")
    if not owners:
        prompts = data.get("_live_prompt_screens") or ()
        if len(prompts) != 1:
            return story
        owners = [prompts[0]] * len(texts)
    # Consume each matching widget at most once, in display order.
    end = len(story)
    for owner, text in reversed(list(zip(owners, texts))):
        row = story[end - 1]
        if (row.get("source") != "screen_text" or row.get("passive_overlay_snapshot")
                or row.get("_visual_content_tokens") or row.get("overlay_delivery_id")):
            break
        if owner and row.get("_screen_tags") == [owner] and row.get("text") == _display_text(text).strip():
            end -= 1
            if end == 0:
                break
    return story[:end]


def format_wait_text(
    data: dict, fmt: str = "text", *, anomalies: str = "errors",
) -> dict:
    """Render wait data, attaching any agent-visible anomaly note.

    See ``anomaly_display_lines`` for what *anomalies* selects.
    """
    surface = PresentedSurface(data)
    projected = dict(data, pending=surface.pending, _button_categories=surface.categories)
    if data.get("story"):
        projected["story"] = _without_prompt_echo(data)
    result = _attach_playback_status(_attach_anomaly_note(
        _format_wait_text_core(projected, fmt, surface), data, anomalies), data, fmt)
    if isinstance(result, dict):
        # Delivery, not state: the rows THIS result carried.
        for key in ("endings", "lifecycle"):
            if data.get(key):
                result[key] = list(data[key])
    if result or fmt == 'json':
        result['controls'] = surface.controls_for(result)
    if data.get("delivery_gaps"):
        result["delivery_gaps"] = list(data["delivery_gaps"])
        result["delivery_note"] = "\n".join(row["text"] for row in data["delivery_gaps"])
        if result.get("text") == "(no new events)":
            # The late block is the news; the sentinel only means "nothing".
            del result["text"]
    if data.get("command_results"):
        result["command_results"] = list(data["command_results"])
        note = "\n".join(_late_command_result_text(row) for row in data["command_results"]
                         if _late_command_result_shown(row))
        if note:
            result["command_result_note"] = note
    if data.get("control_notices"):
        result["control_notices"] = list(data["control_notices"])
        result["control_notice"] = "\n".join(row["text"] for row in data["control_notices"])
    copy_visual_view(result, data)
    return _attach_input_controls(result, data)


def _control_notice_text(event: dict) -> str | None:
    if event.get("type") == "timed_choice_elapsed":
        if event.get("released"):
            return "[Timed choice] The game timer ran out after you released it."
        if event.get("answer_pending") is True:
            # The answer arrived but was still in vnflight's highlight delay.
            return ("[Timed choice] The game timer ran out after your answer arrived, before it "
                    "was applied; the game took its timeout path.")
        return "[Timed choice] The game timer ran out before an answer arrived."
    if event.get("type") == "external_timeout":
        return ("[Waiting for agent] No action arrived before the request timeout. "
                "Human input remains disabled. Choose from the current controls, or "
                "explicitly enable allow_user_override to hand control back.")
    if event.get("type") == "choices_filtered":
        return "[Choices updated] Hidden choices were removed. Use the current numbered controls."
    return None


def _late_command_result_shown(row: dict) -> bool:
    """A late confirm probe that found nothing to click told the agent nothing.

    It succeeded only as a no-op, so it proves neither submission nor a
    problem ("[Late result] Confirmation of your input … succeeded"
    after the story had moved on). The row stays as hook evidence.
    """
    return not (row.get("command") == "after_input_text" and row.get("success") is True
                and row.get("auto_confirm_skipped") and row.get("click_executed") is not True)


def _late_command_result_text(row: dict) -> str:
    identity = render_game_label(row.get("command") or "command")
    if row.get("command") == "after_input_text":
        # The hook's nonce told the agent nothing; its own typed text does
        # ("I couldn't tell which input that late result referred to").
        identity = ("Confirmation of your input “" + render_game_text(row["_input_text"]) + "”"
                    if isinstance(row.get("_input_text"), str)
                    else "Confirmation of an earlier input")
    elif row.get("nonce"):
        identity += " (" + render_game_label(row["nonce"]) + ")"
    if row.get("outcome_unconfirmed") is True and row.get("success") is not True:
        return ("[Late result] " + identity + " ended with its outcome unconfirmed: "
                + render_game_text(row.get("error") or row.get("reason") or "see result")
                + " Do not repeat it blindly.")
    if row.get("success") is True:
        return "[Late result] " + identity + " succeeded" + (
            "; save slot: " + render_game_label(row["slot"]) if row.get("command") == "save" and row.get("slot") else "") + "."
    return "[Late result] " + identity + " failed: " + render_game_text(row.get("error") or row.get("reason") or "see result")


_NUMBER_ONLY_LABEL = re.compile(r"[-+]?[\d.,]+\s*(?:%|/\s*[\d.,]+)?")


# The screen, as one group. Every path that withholds, defers or retires a
# screen (unread story ahead of a decision, a composite command's action,
# a closed stream) removes these, never a hand-picked part of them.
#
# DECISION_FIELDS: the decision surface of composed data (build_state_data,
# a wait's data): the menu, the buttons and their interaction rows, inputs
# and the timer.
DECISION_FIELDS = ("pending", "_pending_raw", "buttons", "input_controls", "_interactions",
                   "_decision_interactions", "_button_categories", "_hidden_menu", "timed_choice",
                   "_sole_option_auto_advancing", "_text_follows", "_live_prompt_screens", "_ended_choice_request_id",
                   "_title_controls")
# BUTTON_BLOCK_FIELDS: what the renderer prints for the screen's buttons
# (and sections.present_sections folds): the block, its recorded rows, the
# numbered controls and the folded sections.
BUTTON_BLOCK_FIELDS = ("buttons", "_buttons_categorized", "controls", "closed_sections", "_closed_sections")
# SCREEN_FIELDS: everything the renderer adds to a reply for the screen:
# the button block, the menu, the screen's raw and interaction rows, the
# inputs with their guidance (a named bar's value), the decision's timer
# with its guidance and the status footer. The timer's pacing sentence is
# ``pacing_guidance`` only while it equals ``_timer_pacing``: any other
# pacing notice is not the screen's (presented_table.without_screen).
TIMER_FIELDS = ("timed_choice", "timer_guidance", "_timer_pacing")
SCREEN_FIELDS = BUTTON_BLOCK_FIELDS + ("pending", "_pending_raw", "_buttons_raw", "interactions", "choices",
                                       "_decision_interactions", "input_controls", "input_guidance",
                                       "_footer", "_status_line", "_stats_summary") + TIMER_FIELDS


def discovery_wait_suffix() -> str:
    return "; {} follows the game if it is still moving.".format(tool_ref("wait"))


def _attach_input_controls(result: dict, data: dict) -> dict:
    """Informational observations never enter the numbered control projection."""
    if "input_controls" not in data:
        return result
    result["input_controls"] = data.get("input_controls") or []
    rows = [row for row in result["input_controls"] if not row.get("operations")]
    # Unnamed keys, scroll bars and drop targets told agents nothing on every
    # response (every agent in one test run called the line noise); JSON keeps the rows.
    # A named bar can carry game state (a status meter), so its value stays.
    # A label that is only a number (the bar's own value text) names nothing.
    named = [row for row in rows if row.get("kind") == "bar" and not row.get("droppable")
             and row.get("destination") != "scroll"
             and isinstance(row.get("label"), str) and row["label"].strip().lower() not in ("", "bar")
             and not _NUMBER_ONLY_LABEL.fullmatch(row["label"].strip())]
    # Neighbouring bars an adapter grouped share one heading: "Skills: A 1/9, B 2/9".
    values, group = [], None
    for row in named:
        value = "%s %s/%s" % (render_game_label(row["label"]), row.get("value", "?"), row.get("range", "?"))
        heading = row.get("group_description") if isinstance(row.get("group_description"), str) else None
        if heading and heading == group:
            values[-1] += ", " + value
        else:
            values.append(render_game_label(heading) + ": " + value if heading else value)
        group = heading
    lines = []
    if values:
        lines.append("Bar values (not operable here): " + "; ".join(values) + ".")
    if rows and not (result.get("controls") or result.get("pending") or result.get("buttons")
                     or result.get("text") or result.get("screen_text") or result.get("story")):
        # Nothing operable and no story is shown: say why, so "vnflight
        # cannot press this" is not mistaken for a busy game. Ordinary
        # narration carries no controls and must not repeat this.
        counts = {}
        for row in rows:
            kind = ("drop target" if row.get("droppable") else
                    "scroll bar" if row.get("kind") == "bar" and row.get("destination") == "scroll"
                    else str(row.get("kind") or "input"))
            counts[kind] = counts.get(kind, 0) + 1
        lines.append("No control vnflight can operate is shown; this screen's inputs ("
                     + ", ".join("%d %s%s" % (count, kind, "" if count == 1 else "s")
                                 for kind, count in counts.items())
                     + ") are discovery only" + discovery_wait_suffix())
    if lines:
        # Keep discovery prose out of story/screen_text: settlement consumes
        # those channels before the final CLI/MCP renderer joins sections.
        result["input_guidance"] = "\n".join(lines)
    return result


def has_selectable_prompt_button(data: dict) -> bool:
    """A control belonging to the current modal or awaited screen."""
    screens = data.get("_live_prompt_screens") or ()
    decision_pause = (data.get("playback_status") or {}).get("pause_reason") == "decision_controls"
    for row in data.get("buttons") or ():
        if not isinstance(row, dict) or not row.get("label") or item_is_disabled(row) or row.get("_category") == "info":
            continue
        owner = row.get("screen")
        if owner in screens:
            return True
        if decision_pause and owner and owner != "quick_menu" and not item_is_default_focus_chrome(row):
            return True
    return False


def _has_actionable_buttons(data: dict) -> bool:
    from .lifecycle import has_actionable_screen_buttons
    buttons = data.get("buttons")
    return isinstance(buttons, list) and has_actionable_screen_buttons(dict(buttons=buttons))


def _attach_playback_status(result: dict, data: dict, fmt: str = "text", *, wall_clock: Any = None) -> dict:
    """Keep observed pacing separate from requested configuration and story."""
    if data.get("unread_story"):
        result["unread_story"] = True
        result["pacing_guidance"] = (
            "There is unread story. No decision is shown yet. Call {} "
            "to read it and receive any controls in order.".format(tool_ref("wait")))
        return result
    timed = data.get("timed_choice")
    if isinstance(timed, dict):
        timed = dict(timed)
        until = timed.pop("running_until", None)
        if (not timed.get("held") and isinstance(until, (int, float)) and not isinstance(until, bool)
                and isinstance(timed.get("remaining"), (int, float))):
            # A running timer (released, or real time) keeps counting down
            # after the game published this sample; say what is left now.
            now_wall = time.time() if wall_clock is None else wall_clock()
            timed["remaining"] = round(max(0.0, min(float(timed["remaining"]), until - now_wall)), 1)
        result["timed_choice"] = timed
        duration = ("a repeating game timer" if timed.get("countdown") else
                    "several game timers" if timed.get("remaining") is None else
                    "about {} seconds remaining".format(timed.get("remaining", "?")))
        outcomes = timed.get('outcomes')
        unknown = (isinstance(outcomes, list) and bool(outcomes)
                   and all(isinstance(row, dict) and row.get('kind') == 'game_defined' for row in outcomes))
        if unknown:
            # An unreadable game callback (a popup that hides itself through
            # Function, say) may end nothing: never state it as a deadline.
            left = ("" if timed.get("countdown") or timed.get("remaining") is None else
                    " with about {} seconds left".format(timed["remaining"]))
            subject = ("A game timer on this screen" if timed.get("timer_count", 1) == 1
                       else "Game timers on this screen")
            verb = "is" if subject.startswith("A ") else "are"
            result["pacing_guidance"] = (
                "{} {} held{}; what it does is not known, so this decision may have no deadline. "
                "Choose a control, or 'Let the time run out' to resume it.".format(subject, verb, left)
                if timed.get("held") and timed.get("mode") != "real_time" else
                "{} {} held{} until this decision is delivered to the agent; what it does is not known.".format(
                    subject, verb, left)
                if timed.get("held") else
                "{} {} running{}; what it does is not known.".format(subject, verb, left))
        else:
            result["pacing_guidance"] = (
                "This decision has {}. The timer is held until this decision is delivered to the agent.".format(duration)
                if timed.get("held") and timed.get("mode") == "real_time" else
                "This decision has {}. Timers are held; choose a control, or 'Let the time run out'.".format(duration)
                if timed.get("held") else
                "This decision has {}; the game timer is running.".format(duration))
        actions = []
        outcomes = timed.get('outcomes')
        for outcome in (outcomes if isinstance(outcomes, list) else [])[:8]:
            if not isinstance(outcome, dict):
                continue
            kind = outcome.get('kind')
            if kind in {'jump', 'call'} and isinstance(outcome.get('target'), str):
                description = outcome.get('description')
                actions.append(render_game_label(description) if isinstance(description, str) else
                               '{} to {}'.format(kind, render_game_label(outcome['target'])))
            elif kind == 'return':
                actions.append('return from the current interaction')
            elif kind == 'nonreturning':
                actions.append('continue with native timer actions')
            else:
                actions.append('game-defined action; no outcome inferred')
        if actions:
            # A game's description may already end its sentence.
            joined = '; '.join(actions)
            result['timer_guidance'] = 'Timer actions: ' + joined + ('' if joined.endswith(('.', '!', '?')) else '.')
        # The timer's sentence is part of the screen (SCREEN_FIELDS).
        result["_timer_pacing"] = result["pacing_guidance"]
        if (data.get("playback_status") or {}).get("pause_reason") != "fixed_rollback":
            return result
    status = data.get("playback_status")
    if not isinstance(status, dict):
        return result
    result["playback_status"] = dict(status)
    if status.get("pause_reason") == "fixed_rollback":
        if (data.get("pending") or {}).get("type") == "choice":
            # replay() returns only the recorded value and skips the game's
            # setup for that choice; acting on the choice runs it.
            result["pacing_guidance"] = (
                "This restored menu is in a fixed-rollback region: only its recorded "
                "answer can be chosen. Use {} on that choice to continue.".format(tool_ref("act")))
            return result
        result["pacing_guidance"] = (
            "This restored interaction is in a fixed-rollback region: its recorded "
            "answer cannot be changed. Use {} to follow the recorded continuation.".format(tool_ref("replay")))
        return result
    if status.get("pause_reason") == "decision_controls":
        if has_selectable_prompt_button(data) and not data.get("pending"):
            if fmt == "quiet" and not result.get("buttons"):
                result["pacing_guidance"] = "Read {} in text format to see this screen's controls.".format(
                    tool_ref("state"))
            else:
                result["pacing_guidance"] = "Choose one of this screen's controls with {}.".format(tool_ref("act"))
            return result
        result["pacing_guidance"] = (
            "This pause is held while a game decision or input form is open. "
            "Use the visible controls or answer the input prompt. You can also use "
            "{} to continue. Waiting alone will not advance the pause, but a "
            "game timer on screen may still run (only menus, called screens and "
            "input prompts hold timers).".format(tool_ref("advance")))
        return result
    if status.get("pause_reason") == "decision_unverified":
        result["pacing_guidance"] = (
            "This pause is held because the current controls could not be verified. "
            "Use {} to continue, or {} to inspect the screen.".format(
                tool_ref("advance"), tool_ref("state")))
        return result
    if status.get("pause_reason") == "dialogue_links":
        result["pacing_guidance"] = (
            "Choose a numbered link with {}, or continue without following a link "
            "with {}. Waiting alone keeps the line open.".format(
                tool_ref("act"), tool_ref("advance")))
        return result
    if status.get("pause_reason") == "held_for_advance":
        pending = data.get("pending") or {}
        returned = bool(status.get("rewind_returned"))
        screen = bool(status.get("called_screen")) or bool(pending.get("_screen_choices"))
        if returned:
            # The game's last rollback point runs straight back to this
            # interaction (Long Live the Queen's defeat page): "applied" alone
            # read as progress, and repeating it changed nothing. Whatever
            # waits here, rewinding again goes no further: said first.
            result["pacing_guidance"] = (
                "This rewind came back to where it started: the game's last rollback point leads "
                "straight back here, so rewinding again goes no further back. Use {} and {} to "
                "return to an earlier point, or continue from here.".format(
                    tool_ref("saves"), tool_ref("load")))
        elif pending.get("type") == "input":
            result["pacing_guidance"] = (
                "The restored input prompt is held for inspection. Use {} "
                "to answer it, then follow its confirmation guidance.".format(tool_ref("input_text")))
            return result
        elif screen:
            # A called screen (a game's own choice screen included) waits for
            # one of its controls; advance() cannot dismiss it.
            result["pacing_guidance"] = (
                "The restored screen is held for inspection. Use {} on one of its controls, or "
                "{} again to go further back.".format(tool_ref("act"), tool_ref("rewind")))
            return result
        elif pending.get("type") == "choice":
            result["pacing_guidance"] = (
                "The restored menu is held for inspection. Use {} on a visible choice; "
                "{} cannot answer a menu.".format(tool_ref("act"), tool_ref("advance")))
            return result
        elif status.get("line_awaits_click") is False and _has_actionable_buttons(data):
            # No line or pause waits for a click (LLtQ's weekend screen):
            # advance() has nothing to dismiss; the screen's controls go on.
            result["pacing_guidance"] = (
                "The restored screen is held for inspection. Use {} on one of its controls, or "
                "{} again to go further back.".format(tool_ref("act"), tool_ref("rewind")))
            return result
        elif status.get("auto_advance_requested") is True or status.get("auto_forward_held"):
            # The next wait, or an act that ran, releases the hold
            # (handlers._release_rewind_hold).
            result["pacing_guidance"] = (
                "The rewind landed here and holds the game. Rewind again to go further back, "
                "use {} to continue one line, or {} to release the hold and return to your "
                "current pacing settings.".format(
                    tool_ref("advance"), tool_ref("wait")))
        else:
            result["pacing_guidance"] = (
                "The rewind landed here and holds the game. Rewind again to go further back, "
                "or use {} to continue; waiting alone will not advance it.".format(tool_ref("advance")))
        # Page content only, after the last rolled-back notice: that notice
        # is a story row itself, and text before it is the abandoned page.
        rows = [row for row in (data.get("story") or ()) if isinstance(row, dict)]
        boundaries = [i for i, row in enumerate(rows) if row.get("source") == "timeline_boundary"]
        after = rows[boundaries[-1] + 1:] if boundaries else rows
        shown = (result.get("screen_text") or data.get("_screen_texts") or bool(after)
                 or bool(boundaries and rows[boundaries[-1]].get("_landed_line"))
                 or bool(pending))
        if not shown and returned:
            result["pacing_guidance"] += (
                " Text a game draws itself may not appear in replies ({} shows the "
                "screen).".format(tool_ref("screenshot")))
        elif not shown:
            # A landing with nothing to read (LLTQ's defeat page drew its own
            # text and spanned several rollback steps) says where to look.
            result["pacing_guidance"] += (
                " Text a game draws itself may not appear in replies ({} shows the "
                "screen), and one screen can span several rewind steps; {} reaches "
                "earlier saves.".format(tool_ref("screenshot"), tool_ref("load")))
        return result
    if (status.get("pause_reason") == "native_afm_disabled"
            and status.get("auto_advance_requested") is True
            and status.get("native_afm_enabled") is False
            and status.get("mode") == "afm"):
        if _TEXT_INTERFACE[0] == "mcp":
            resume = ("or, if {} is available, apply one of its listed profiles "
                      "that enables auto-advance".format(tool_ref("set_profile", ...)))
        else:
            resume = "or {} to resume automatic dialogue".format(tool_ref("cmd", "auto_advance_on"))
        result["pacing_guidance"] = (
            "Auto-advance is requested, but native auto-forward is off. "
            "Use {} to continue manually, {}.".format(tool_ref("advance"), resume))
    return result


def _format_wait_text_core(data: dict, fmt: str = "text", surface=None) -> dict:
    """Format structured wait data.

    fmt:
      "text"  — separate keys: text, status, pending, buttons (default)
      "json"  — structured dicts (topics, choices as lists)
      "quiet" — same as text but suppresses navigation/info/stats
    """
    if fmt == "json":
        return _format_wait_json(data, surface)

    quiet = fmt == "quiet"
    out: dict[str, Any] = {}

    # Pending metadata.
    pending = data.get("pending")

    # Story text.  When an overlay is active and current overlay text is
    # available, drop historical screen_text events for that overlay; the
    # current screen snapshot is more authoritative and avoids modal repeats.
    story = data.get("story", [])
    story_seen_lines: set[str] = set()
    rendered_story_lines: set[str] = set()
    story_seen_occurrences: set[str] = set()
    story_seen_delivery_ids: set[int] = set()
    stat_rows: list[dict] = []
    if story:
        lines = []
        render_sections = []
        skip_screen_text_story = bool(
            data.get("_overlay_active") and data.get("_screen_texts"))
        for item in story:
            if (
                skip_screen_text_story
                and item.get("source") == "screen_text"
                and not item.get("passive_overlay_snapshot")
            ):
                continue
            if _prompt_echo(item, pending):
                continue
            itype = item.get("type", "")
            if itype == "stat_delta":
                # Placed after the loop: only story gives a delta a position.
                if not quiet and item.get("deltas"):
                    lines.append(None)
                    render_sections.append(story_section(item))
                    stat_rows.append(item)
                continue
            section = story_section(item) if itype in {"dialogue", "narration", "anomaly"} else None
            line = section["text"] if section is not None else None
            delivery_id = item.get("overlay_delivery_id")
            identified_overlay = (
                item.get("passive_overlay_snapshot")
                and type(delivery_id) is int
            )
            occurrence_id = item.get("_occurrence_id")
            occurrence_ids = item.get("_occurrence_ids") or ([occurrence_id] if isinstance(occurrence_id, str) else [])
            identified_occurrence = bool(occurrence_ids)
            append_line = False
            if line and identified_overlay:
                if delivery_id not in story_seen_delivery_ids:
                    story_seen_delivery_ids.add(delivery_id)
                    append_line = True
            elif line and identified_occurrence:
                if any(identity not in story_seen_occurrences for identity in occurrence_ids):
                    story_seen_occurrences.update(occurrence_ids)
                    append_line = True
            elif line and line not in story_seen_lines:
                story_seen_lines.add(line)
                append_line = True
            if append_line:
                lines.append(line)
                # Screen echoes are textual; story delivery is occurrence-based.
                # Keep these independent so repeated dialogue is still delivered.
                rendered_story_lines.update(story_section(item, protect_text=False)["text"].splitlines())
                render_sections.append(section)
        if any(line is not None for line in lines):
            lines = [line if line is not None else section["text"]
                     for line, section in zip(lines, render_sections)]
        else:
            # No story: the status line tells the change, as it always did.
            lines, render_sections, stat_rows = [], [], []
        if lines:
            out["text"] = "\n".join(lines)
            # Handlers merge promoted waits using this exact occurrence plan.
            # Older shims still fall back to the aggregate text reconstruction.
            out["_story_render_sections"] = render_sections

    # Status text (suppressed in quiet mode).
    if not quiet:
        status = data.get("status", {})
        if status:
            status_lines = []
            # Stats updates are diagnostics. The current state footer already
            # carries player-facing stats, so keep them in the status channel
            # rather than as raw story/event lines.
            if status.get("stats"):
                parts = []
                # A delta told in the story is not told again here; the
                # line keeps the current value.
                told_inline = {d["stat"] for row in stat_rows for d in row["deltas"]}
                for stat in status["stats"]:
                    if not isinstance(stat, dict):
                        continue
                    name = stat.get("stat")
                    if not name:
                        continue
                    value = stat.get("value")
                    delta = stat.get("delta")
                    if isinstance(delta, (int, float)) and delta and name not in told_inline:
                        parts.append(f"{render_game_label(name)}: {_stat_value_text(value)} ({display_number(delta, signed=True)})")
                    elif delta == "removed":
                        # A stat the game stopped publishing is an absence, not
                        # an event: the agent sees it gone from the footer.
                        # "removed"/"no longer shown" read as facts about the
                        # world (Echoes' marcus_location). JSON keeps it.
                        continue
                    else:
                        parts.append(f"{render_game_label(name)}: {_stat_value_text(value)}")
                if parts:
                    status_lines.append("(stats updated: " + ", ".join(parts) + ")")
            for detail in status.get("auto_skipped_details", []):
                status_lines.append(f"(unavailable alternatives for {render_game_label(detail['label'])})")
                status_lines.extend(
                    f"  [unavailable] {render_game_label(label)}"
                    for label in _auto_skipped_disabled_choices(detail)
                )
            for r in status.get("resolved", []):
                label = r["label"]
                if label == "__aborted__":
                    continue  # Engine flow change — not a real choice.
                if r.get("by") == "other":
                    status_lines.append("[menu ended without a pick]")
                    continue
                if r.get("by") == "user":
                    continue  # In story order.
                status_lines.append(f"[chose] {render_game_label(label)}")
            if status.get("inventory"):
                status_lines.append(("[inventory] " if status.get("inventory_current") else "[inventory updated] ") + ", ".join(render_game_label(item) for item in status["inventory"]))
            if status_lines:
                out["status"] = "\n".join(status_lines)

    # Pending and buttons — handle overlay detection.
    btns = data.get("buttons", [])
    overlay_active = data.get("_overlay_active", False)

    # An input screen is often itself modal. The overlay replaces choices,
    # not its own editable prompt; state and wait must expose the same input.
    if pending and (not overlay_active or pending.get("type") == "input"):
        seen_texts = {
            _story_echo_key(item.get("text"))
            for item in data.get("story") or []
            if isinstance(item, dict)
            and item.get("type") in ("narration", "dialogue")
            and str(item.get("text") or "").strip()
        }
        out["pending"] = format_pending_text(pending, seen_texts=seen_texts)
        out["_pending_raw"] = data.get("_pending_raw")
        if isinstance(presentation_snapshot(data), dict):
            copy_presentation(out, data)

    # Overlay screen texts (e.g. journal content, character stats).
    screen_texts = data.get("_screen_texts")
    if screen_texts:
        unique_screen_texts = []
        seen_screen_texts: set[str] = set()
        # A screen that only repeats narration of this result is left out
        # whole; one that also shows other rows keeps every row (a stock row
        # equal to a story line is still in the stock). The shim
        # sends one entry per Text widget, so the owning screen decides; an
        # entry list without owners is one screen.
        owners = data.get("_screen_text_owners")
        if not (isinstance(owners, list) and len(owners) == len(screen_texts)):
            owners = [None] * len(screen_texts)
        screen_lines: dict[Any, list[str]] = {}
        for owner, text in zip(owners, screen_texts):
            if not _is_pending_input_prompt_echo(text, pending):
                screen_lines.setdefault(owner, []).extend(
                    line for line in str(text).splitlines() if line.strip())
        told_screens = {owner for owner, lines in screen_lines.items()
                        if lines and all(line in rendered_story_lines for line in lines)}
        for owner, text in zip(owners, screen_texts):
            if _is_pending_input_prompt_echo(text, pending) or owner in told_screens:
                continue
            text = _display_text(str(text)).strip()
            if not text:
                continue
            if text not in seen_screen_texts:
                seen_screen_texts.add(text)
                unique_screen_texts.append(render_game_text(text))
        if unique_screen_texts:
            out["screen_text"] = "\n".join(unique_screen_texts)
            if out.get("_story_render_sections"):
                # A render plan owns both story channels. Keep the current
                # modal body in that plan when narration also arrived.
                out["_story_render_sections"].append({
                    "channel": "screen_text", "text": out["screen_text"],
                })

    note = hidden_menu_note(data)
    if note:
        out["overlay_note"] = note

    if btns:
        out["_buttons_raw"] = btns
        if 'buttons' in surface.visible_sections():
            cats = _quiet_button_categories(surface.buttons, fmt)
            formatted = format_categorized_buttons(
                cats, data.get("_button_categories"))
            if formatted:
                out["buttons"] = formatted
            out["_buttons_categorized"] = cats

    if data.get("stream_closed"):
        out["stream_closed"] = True
        if data.get("process"):
            out["process"] = data["process"]
    footer = data.get("_footer")
    if footer and isinstance(footer, str):
        out["_footer"] = footer
    if not out:
        out["text"] = "(no new events)"
    return out


def _has_actionable_wait_buttons(buttons: Any) -> bool:
    if not isinstance(buttons, list):
        return False
    return any(
        isinstance(button, dict)
        and bool(str(button.get("label") or "").strip())
        and not item_is_disabled(button)
        for button in buttons
    )


def _has_actionable_wait_pending(pending: Any) -> bool:
    if not isinstance(pending, dict):
        return False
    actions = pending.get("actions") or []
    if any(
        isinstance(action, dict)
        and bool(str(action.get("label") or "").strip())
        and not item_is_disabled(action)
        for action in actions
    ):
        return True
    return _pending_owns_story_interaction(pending)


def _pending_owns_story_interaction(pending: Any) -> bool:
    """HUD actions printed beside a disabled menu do not hide other controls."""
    if not isinstance(pending, dict):
        return False
    if pending.get("type") in ("input", "input_request"):
        # A text prompt lists no other actions of its own: buttons beside an
        # editable field ("Random name", "Start") stay visible and numbered.
        # A modal input screen's covered buttons are already filtered out.
        return False
    if pending.get("type") != "choice":
        return True
    choices = pending.get("choices") or []
    return any(
        isinstance(choice, dict)
        and not _is_suppressed_pending_choice(choice)
        and not choice.get("disabled")
        and not choice.get("caption")
        for choice in choices
    )


def _json_button_summary(by_category: dict) -> dict:
    """JSON's per-category button summary: each row worded as text shows it."""
    summary = {}
    for category, rows in by_category.items():
        labels = []
        for row in rows:
            label = row['label'] + _control_description_suffix(row)
            # INFO rows are information, never controls; text marks none.
            labels.append(_mark_disabled(label) if row.get('disabled') and category != 'info' else label)
        summary[category] = labels
    return summary


def _prompt_echo(row: dict, pending: dict | None) -> bool:
    return (row.get("source") == "screen_text"
            and _is_pending_input_prompt_echo(row.get("text"), pending))


def _format_wait_json(data: dict, surface=None) -> dict:
    """Format wait data as structured JSON (no text rendering)."""
    surface = surface or PresentedSurface(data)
    out: dict[str, Any] = {}

    # JSON tells stat changes once, structured, in status.stats.
    pending = data.get("pending")
    story = [row for row in data.get("story", [])
             if row.get("type") != "stat_delta" and not _prompt_echo(row, pending)]
    if story:
        out["story"] = public_story_rows(story)
        out["_story_rows"] = story

    status = data.get("status", {})
    if status:
        out["status"] = status

    if pending:
        out["pending"] = pending
        out["_pending_raw"] = data.get("_pending_raw")

    # The open panel or page body, as state JSON carries it.
    captions = [text for text in data.get("_screen_texts") or ()
                if not _is_pending_input_prompt_echo(text, pending)]
    if captions:
        out["screen_text"] = captions

    note = hidden_menu_note(data)
    if note:
        out["overlay_note"] = note

    btns = data.get("buttons", [])
    if btns:
        out["_buttons_raw"] = btns
        if surface.buttons:
            # Keep JSON's residual category summaries, including information
            # that pending.actions deliberately omits. PresentedSurface has
            # already removed the controls listed in that pending block.
            out["buttons"] = _json_button_summary(surface.buttons)
            out["_buttons_categorized"] = surface.buttons

    if data.get("stream_closed"):
        out["stream_closed"] = True
        if data.get("process"):
            out["process"] = data["process"]
    return out


def _format_pending_action_groups(
    actions: list[dict],
    extra_categories: dict[str, dict] | None = None,
) -> list[str]:
    """Group categorized pending actions under `--- CATEGORY ---` headers.

    Mirrors format_interactions' per-category rendering (get_category_meta +
    compact/pipe vs. numbered) so the pending / wait() block shows trailing
    non-choice buttons (e.g. Roadwarden's quick-menu navigation) the same way
    state()'s screen rendering does, rather than as bare `act "label"` lines.
    """
    actions = render_game_fields(actions)
    meta, _order = get_category_meta(extra_categories)
    buckets: Dict[str, List[dict]] = {}
    for action in actions:
        buckets.setdefault(action["category"], []).append(action)

    lines: list[str] = []
    for cat in _ordered_categories(buckets.keys(), extra_categories):
        entries = buckets.get(cat)
        if not entries:
            continue
        header_text, _hint, compact = meta.get(
            cat, (cat.upper(), "act_label", False))
        lines.append("")
        lines.append(f"--- {render_game_label(header_text)} ---")
        if compact:
            parts = []
            for action in entries:
                label = action.get("label", "?") + _control_description_suffix(action)
                if item_is_disabled(action):
                    parts.append(_mark_disabled(label))
                else:
                    parts.append(label)
            lines.append("  " + "  |  ".join(parts))
        else:
            for action in entries:
                label = action.get("label", "?")
                annotation = action.get("annotation", "")
                ann_suffix = (f" — {annotation}" if annotation else "") + _control_description_suffix(action)
                if item_is_disabled(action):
                    lines.append(f"  -: {_mark_disabled(label)}{ann_suffix}")
                elif action.get("index") is not None:
                    lines.append(f"  {action['index']}: {label}{ann_suffix}")
                else:
                    lines.append(f'  {act_call(label)}{ann_suffix}')
        if cat in ("adjustments", "drags"):
            lines.append(category_hint(meta[cat][1]))
    return lines


def _has_enabled_choice(choices) -> bool:
    """A row the agent can pick (captions are prompt text, not options)."""
    return any(isinstance(c, dict) and not _is_suppressed_pending_choice(c)
               and not c.get("disabled") and not c.get("caption") for c in choices or ())


def pending_requires_choice(raw) -> bool:
    """Whether a raw pending is a menu the agent must pick from.

    The rule behind the CHOICE REQUIRED header, decided on data rather than
    the rendered text, whose labels are game-written.
    """
    if not isinstance(raw, dict) or raw.get("type") not in ("choice_request", "choices", "choice"):
        return False
    pending = raw if raw.get("type") == "choice" else _build_pending(raw)
    return not pending.get("auto_advancing") and _has_enabled_choice(pending.get("choices"))


def automatic_scene_hint() -> str:
    return "This moves on by itself; use {} to follow it.".format(tool_ref("wait"))


def format_pending_text(
    pending: dict, *, seen_texts: set[str] | None = None,
) -> str:
    """Format structured pending data as text.

    *seen_texts* (story-echo keys of narration/dialogue already rendered
    in the same output) suppresses a caption that merely repeats one of
    them: Roadwarden's epilogue menu carries the paragraph as its own
    caption, so the agent read every paragraph twice.
    """
    raw_choices = pending.get("choices") if isinstance(pending.get("choices"), list) else []
    pending = render_game_fields(pending)
    if pending["type"] == "choice":
        # Flattening keeps one label per row; the game's own line breaks
        # come from the raw label (StP: one button, three bulleted lines).
        raw_labels = {id(rendered): raw.get("label") for raw, rendered
                      in zip(raw_choices, pending.get("choices") or ())
                      if isinstance(raw, dict) and isinstance(rendered, dict)}
        choices = [
            c for c in pending.get("choices", [])
            if not _is_suppressed_pending_choice(c)
        ]
        auto_advancing = pending.get("auto_advancing", False)
        has_enabled = _has_enabled_choice(choices)
        if auto_advancing:
            lines = ["--- THE SCENE CONTINUES ---"]
        elif not has_enabled:
            # A menu with nothing selectable is usually a waypoint the game
            # expects you to leave by another control (Roadwarden: 'Use the
            # travel button'); a header read as a dead end (owner decision).
            lines = []
        else:
            lines = ["--- CHOICE REQUIRED ---"]
        # Caption(s): the menu's prompt line(s), shown unnumbered up top.
        for c in choices:
            if c.get("caption"):
                cap = _display_text(c.get("label") or "").strip()
                if not cap:
                    continue
                # Labels and story text already crossed the shim's raw-text
                # boundary. Literal braces are data here, never markup.
                if seen_texts and _story_echo_key(cap) in seen_texts:
                    continue
                lines.append(f"  | {cap}")
        # Enabled choices (numbered, or keyed by ID when available).
        for c in choices:
            if c.get("disabled") or c.get("caption"):
                continue
            raw_label = raw_labels.get(id(c), c["label"])
            if auto_advancing:
                # No number: a numbered row invites act(), which then races
                # the auto-skip (a Slay the Princess refusal). wait() follows it.
                lines.extend(label_row_lines("  (only option, will be taken automatically: ",
                                             raw_label, ")" + choice_line_suffix(c)))
                continue
            key = c["index"]
            lines.extend(label_row_lines(f"  {key}: ", raw_label, choice_line_suffix(c, key)))
        # Disabled choices (shown as unavailable hints).
        # Skip empty/whitespace labels and bare "(disabled)" sentinels —
        # they are placeholder entries that provide no information.
        def _is_real_disabled(c):
            lbl = (c.get("label") or "").strip()
            return bool(lbl) and lbl != "(disabled)"
        disabled = [c for c in choices
                    if c.get("disabled") and _is_real_disabled(c)]
        if disabled:
            lines.append("")
            lines.append("  Unavailable:")
            for c in disabled:
                raw_label = raw_labels.get(id(c), c["label"])
                lines.extend(label_row_lines("  - ", raw_label, choice_line_suffix(c)))
        # Trailing non-choice actions (promoted CTAs + screen navigation).
        # Uncategorized actions (mod-promoted story buttons) keep their bare
        # `act "label"` lines.  Categorized actions (e.g. quick-menu
        # navigation) are grouped under their `--- CATEGORY ---` header — the
        # same rendering state() uses — instead of reading as loose choices.
        actions = [
            action for action in pending.get("actions") or []
            if (
                isinstance(action, dict)
                and str(action.get("label") or "").strip()
                and not _is_suppressed_pending_action(action)
                and (action.get("category") or not item_is_disabled(action))
            )
        ]
        bare_actions = [a for a in actions if not a.get("category")]
        categorized_actions = [a for a in actions if a.get("category")]
        if bare_actions:
            lines.append("")
            for action in bare_actions:
                label = action.get("label", "?")
                annotation = action.get("annotation", "")
                suffix = (f" — {annotation}" if annotation else "") + _control_description_suffix(action)
                lines.append(f'  {act_call(label)}{suffix}')
        if categorized_actions:
            lines.extend(_format_pending_action_groups(
                categorized_actions, pending.get("_button_categories")))
        if auto_advancing:
            lines.append("")
            lines.append(automatic_scene_hint())
        elif not has_enabled:
            guidance = _no_enabled_choices_guidance(
                action.get("category") for action in actions if not item_is_disabled(action))
            if guidance:
                lines.append("")
                lines.append(guidance)
        return "\n".join(lines)
    elif pending["type"] == "input":
        prompt = pending.get("prompt", "Enter text")
        if pending.get("prompt_unverified") is True:
            prompt = f"Prompt (unverified): {prompt}"
        default = pending.get("default")
        if not pending.get("masked") and default not in (None, ""):
            prompt = f"{prompt} (default: {default})"
        if pending.get("covered"):
            back_ref = tool_ref("back")
            return (f"--- INPUT COVERED ---\n{prompt}\n\n"
                    f"Use the visible controls or {back_ref} to close the covering game menu and resume this input. "
                    "If text was already accepted, it will resume automatically; do not submit it again.")
        hint = "Answer with {}.".format(tool_ref("input_text", "your text", invocation=True))
        return f"--- INPUT REQUIRED ---\n{prompt}\n\n{hint}"
    return f"--- PENDING: {pending['type']} ---"


# ---------------------------------------------------------------------------
# Anomaly formatting
# ---------------------------------------------------------------------------

# Detail keys lifted from `details` into the rendered summary, ordered by
# importance. Skipped when missing / empty so summaries stay short.
ANOMALY_VISIBILITY_MODES = ("off", "errors", "all")

# Anomaly kinds that mean the GAME IS BROKEN, not that a scrape looked odd.
# Everything else (duplicate_buttons, choice_count_mismatch,
# empty_screen_with_choices, orphaned_choice_screen, menu_index_out_of_range)
# is diagnostic: it was interleaved with dialogue until 578c4247 moved all
# anomalies into the status channel, where nothing rendered them. Errors ride
# the agent-facing channel again; the noisy kinds stay opt-in.
ANOMALY_ERROR_KINDS = frozenset({"renpy_exception"})

_ANOMALY_NOTE_MAX_CHARS = 240
_ANOMALY_NOTE_MAX_LINES = 3


def anomaly_is_error(kind: Any, message: Any = "") -> bool:
    """True when this anomaly means the game itself failed."""
    if str(kind or "").strip().lower() in ANOMALY_ERROR_KINDS:
        return True
    lowered = str(message or "").lower()
    return "ren'py exception" in lowered or "renpy exception" in lowered


def _anomaly_kind_and_message(entry: Any) -> tuple[str, str]:
    """Split a status string ("kind: msg") or a raw anomaly event."""
    if isinstance(entry, dict):
        details = entry.get("details")
        details = details if isinstance(details, dict) else {}
        kind = (
            entry.get("kind")
            or entry.get("type")
            or details.get("type")
            or "unknown"
        )
        if str(kind) == "anomaly":
            kind = details.get("type") or entry.get("kind") or "unknown"
        kind = str(kind)
        # Same text as the wait path builds from the event stream
        # (build_wait_data: "kind: message"), so a latched copy of an
        # anomaly and its streamed original render as one line.
        message = entry.get("message") or details.get("message")
        if message:
            return kind, str(message)
        text = format_anomaly_text(entry)
        if text.startswith(kind):
            text = text[len(kind):].strip()
        return kind, text
    text = str(entry or "")
    kind, sep, message = text.partition(": ")
    if not sep:
        return "unknown", text
    return kind, message


def anomaly_display_lines(entries: Any, mode: str = "errors", *, ended: bool = False) -> list[str]:
    """Agent-facing lines for anomalies, per visibility mode.

    mode: "off" (render nothing), "errors" (game failures only, default),
    "all" (every anomaly, including scrape diagnostics).
    """
    if not entries or mode == "off":
        return []
    if mode not in ANOMALY_VISIBILITY_MODES:
        mode = "errors"
    if isinstance(entries, (str, dict)):
        entries = [entries]
    lines: list[str] = []
    error_kinds: set = set()
    for entry in entries:
        kind, message = _anomaly_kind_and_message(entry)
        is_error = anomaly_is_error(kind, message)
        if mode == "errors" and not is_error:
            continue
        if is_error:
            # One GAME ERROR per kind: one exception fires the exception
            # hook's anomaly and then the screen detector's generic one, and
            # both carried the same recovery guidance. The first is kept.
            if kind in error_kinds:
                continue
            error_kinds.add(kind)
        flat = " ".join(str(message or "").split())
        if len(flat) > _ANOMALY_NOTE_MAX_CHARS:
            flat = flat[:_ANOMALY_NOTE_MAX_CHARS - 1].rstrip() + "…"
        label = "GAME ERROR" if is_error else "anomaly"
        line = f"{label} ({kind})"
        if flat:
            line += f": {flat}"
        if is_error and ended:
            # The ending resolved the error, as the bridge latch does; there
            # is no screen left to dismiss.
            line = line.rstrip(". ") + ". The game closed after this error."
        elif is_error:
            line = line.rstrip(". ")
            line += (
                ". The game may be showing its exception screen. {} and use {}"
                " on a visible recovery control (for example, {} or {})."
                " Neither {} nor {} dismisses this screen;"
                " story choices will not respond until it is dismissed."
            ).format(tool_ref("state", verb="Read"), tool_ref("act"),
                     tool_ref("act", target="Ignore", phrase=False), tool_ref("act", target="Rollback", phrase=False),
                     tool_ref("back"), tool_ref("rewind"))
        if line not in lines:
            lines.append(line)
    return lines[:_ANOMALY_NOTE_MAX_LINES]


def _anomaly_latch_is_current(anomaly: Any) -> bool:
    """True while a latched anomaly still describes the game's situation.

    The bridge marks the latch resolved when a later story event arrives
    (dialogue, menu, lifecycle boundary), so "current" means no story
    progress since the anomaly: an exception screen that is still up stays
    reported however long it has been up, and a recovered one goes quiet
    as soon as play continues. Age plays no part.
    """
    if not isinstance(anomaly, dict):
        return False
    if not isinstance(anomaly.get("_latched_at"), (int, float)):
        # Every bridge we ship stamps the latch (same artifact, same build).
        # An unstamped latch is malformed, not old.
        return False
    return "_resolved_at" not in anomaly


def _anomaly_entries_from_data(data: Any) -> list:
    """Collect anomaly entries from wait data or state data."""
    if not isinstance(data, dict):
        return []
    entries: list = []
    status = data.get("status")
    if isinstance(status, dict):
        found = status.get("anomalies")
        if isinstance(found, list):
            entries.extend(found)
    found = data.get("anomalies")
    if isinstance(found, list):
        entries.extend(found)
    elif isinstance(found, (str, dict)):
        entries.append(found)
    return entries


def _attach_anomaly_note(out: Any, data: Any, mode: str) -> Any:
    """Set out["anomaly_note"] when visible anomalies are present."""
    if not isinstance(out, dict):
        return out
    # A closed stream has no recovery controls; only a known process exit is
    # described as the game closing (a reservation can end, exit unconfirmed).
    closed = bool(isinstance(data, dict) and data.get("stream_closed"))
    exited = False
    if closed:
        rows = data.get("lifecycle") or ()
        exited = (data.get("process") in ("exiting", "gone")
                  or any(row.get("type") in ("process_exiting", "process_gone")
                         or (row.get("type") == "reservation_ended"
                             and row.get("process") in ("exiting", "gone")) for row in rows))
    lines = anomaly_display_lines(_anomaly_entries_from_data(data), mode, ended=closed)
    if closed and not exited:
        lines = [line.replace("The game closed after this error.",
                              "The session's stream closed after this error.") for line in lines]
    if lines:
        out["anomaly_note"] = "\n".join(lines)
    return out


ANOMALY_DETAIL_KEYS = (
    "screen", "label", "kind", "request_id", "index", "expected", "actual",
    "exception", "message", "missing", "duplicates",
)


def format_anomaly_text(ev: dict) -> str:
    """Build a human-readable summary from a vnflight anomaly event.

    Anomaly events ship as ``{"type": "anomaly", "kind": "...", "details": {...}}``
    with no ``text`` field — the watchdog/shim layer assumes consumers
    render ``kind`` + ``details``. This helper is the single canonical
    formatter shared between the vnflight CLI / tool handlers and any
    other client so all anomaly surfaces read the same way.
    """
    if not isinstance(ev, dict):
        return ""
    if ev.get("text"):
        return render_game_text(ev["text"])
    kind = ev.get("kind") or "unknown"
    details = ev.get("details") or {}
    parts: list = [render_game_label(kind)]
    if isinstance(details, dict):
        for key in ANOMALY_DETAIL_KEYS:
            val = details.get(key)
            if val in (None, "", [], {}):
                continue
            if isinstance(val, (list, tuple)):
                rendered = ", ".join(render_game_label(x) for x in val[:3])
                if len(val) > 3:
                    rendered += f", … (+{len(val) - 3})"
                parts.append(f"{key}=[{rendered}]")
            else:
                rendered = render_game_label(val)
                if len(rendered) > 80:
                    rendered = rendered[:77] + "..."
                parts.append(f"{key}={rendered}")
    return " ".join(parts)


def anomaly_summary(ev: dict) -> dict:
    """Optional library projection of an anomaly as kind/summary/details.

    Frontends use their own complete result projection; this helper remains
    available to callers that only need a standalone anomaly summary.
    """
    if not isinstance(ev, dict):
        return {}
    return {
        "kind": ev.get("kind") or "unknown",
        "summary": format_anomaly_text(ev),
        "details": ev.get("details") or {},
    }


# ---------------------------------------------------------------------------
# State formatting
# ---------------------------------------------------------------------------

def prompt_screens(game_state: dict) -> list:
    """Screens whose own text is the current question: modal popups and the
    screens the interaction awaits (a called screen, or a shown screen whose
    Return buttons a ui.interact() waits on)."""
    tags = list(game_state.get("modal_screens") or [])
    for awaited in game_state.get("awaited_screens") or ():
        if awaited not in tags:
            tags.append(awaited)
    return tags


def run_info(raw: dict, lifecycle: dict | None = None, pending: dict | None = None) -> dict | None:
    """The game's read-only run information in one /state read, or None
    when there is no run to describe (the title screen, or before gameplay).

    Returns ``{"stats": dict or None, "inventory": list, dict or None,
    "info_blocks": dict}``: the adapter's stats with its private keys
    (``_summary``, ``_inventory_label``...), the inventory as the shim sent
    it, and the adapter's info block metadata. Precedence: stats from
    game_state (live) > the read's own stats > the pending request's
    snapshot > the newest transcript event; inventory from game_state >
    the read's own. The bridge deliberately freezes the terminal run
    snapshot while Ren'Py resets its store, but that snapshot is historical
    once the main menu is visible and must not be presented as live state.
    State, the act and wait footers and the info tool all read this.
    """
    if lifecycle is None:
        lifecycle = classify_lifecycle(raw)
    if (lifecycle.get("context") in ("main_menu", "menu")
            or raw.get("gameplay_seen") is False):
        return None
    game_state = raw.get("game_state") or {}
    stats = game_state.get("stats")
    if stats is None and 'stats' not in game_state:
        stats = raw.get("stats", (raw.get("config") or {}).get("stats"))
    if stats is None and 'stats' not in game_state and pending:
        stats = pending.get("stats")
    if stats is None and 'stats' not in game_state:
        for ev in reversed(raw.get("transcript", [])):
            ev_stats = ev.get("stats")
            if ev_stats and isinstance(ev_stats, dict):
                stats = ev_stats
                break
    inventory = game_state.get("inventory")
    if 'inventory' not in game_state:
        inventory = raw.get("inventory")
    blocks = game_state.get("info_blocks")
    return {"stats": stats if isinstance(stats, dict) else None,
            "inventory": inventory,
            "info_blocks": blocks if isinstance(blocks, dict) else {}}


def build_state_data(raw: dict) -> dict:
    """Build structured state data from raw bridge /state response.

    Data priority: game_state (live, post-transform) > pending_request
    (snapshot from menu creation) > screen (cached screen_content) >
    transcript (historical).
    """
    if raw.get("reservation_ended"):
        return {"status": "ended", "_effective_status": "ended", "stream_closed": True,
                "reservation_ended": True, "process": raw.get("process") or "unconfirmed",
                "controls": []}
    if raw.get("status") == "ended":
        # The game process is exiting or gone: whatever surface is cached
        # (archival may still be pending) is not a live control.
        return {"status": "ended", "_effective_status": "ended", "stream_closed": True,
                "process": raw.get("process") or "unconfirmed", "controls": []}
    status = raw.get("status", "unknown")
    lifecycle = classify_lifecycle(raw)
    data: dict[str, Any] = {
        "status": status,
        "_effective_status": lifecycle["effective_status"],
        "_lifecycle": lifecycle,
    }
    value = presentation_from_state(raw)
    set_presentation(data, snapshot=value.get("snapshot"), decision=value.get("decision"),
                     visual_view=value.get("visual_view"))
    # Dispatch evidence uses the same current-request rule as the client, even
    # before the first screen scrape. Keep it separate from layout-only rows.
    data["_decision_interactions"] = _normalize_interaction_disabled(decision_interactions(raw))
    # The bridge latches the last anomaly on /state and /status. Keep it on
    # the state data so renderers (and JSON consumers) can see a crashed game
    # without diffing the event stream — but only while it is still current
    # (unresolved: no story progress since). A resolved latch is kept under
    # _stale_anomaly for diagnostics and never presented as happening now.
    sticky_anomaly = raw.get("anomaly")
    if isinstance(sticky_anomaly, dict) and sticky_anomaly:
        if _anomaly_latch_is_current(sticky_anomaly):
            data["anomalies"] = [sticky_anomaly]
        else:
            data["_stale_anomaly"] = sticky_anomaly

    game_state = raw.get("game_state") or {}
    if game_state.get("ended_choice_request_id") and not raw.get("pending_request"):
        data["_ended_choice_request_id"] = game_state["ended_choice_request_id"]
    if "modal_screens" in game_state or "awaited_screens" in game_state:
        data["_live_prompt_screens"] = prompt_screens(game_state)
    modal_texts = game_state.get("modal_texts_by_screen") or {}
    current_modal_owned = [(tag, text) for tag in data.get("_live_prompt_screens", [])
                           for text in modal_texts.get(tag, [])]
    if current_modal_owned:
        data["_screen_texts"] = [text for _, text in current_modal_owned]
        # One entry per Text widget: the owning screen decides echoes.
        data["_screen_text_owners"] = [tag for tag, _ in current_modal_owned]
    if "input_controls" in game_state:
        data["input_controls"] = list(game_state.get("input_controls") or [])
    if isinstance(game_state.get("operator_policy"), dict):
        data["operator_policy"] = dict(game_state["operator_policy"])
    if isinstance(game_state.get("playback_status"), dict):
        data["playback_status"] = dict(game_state["playback_status"])
    if isinstance(game_state.get("timed_choice"), dict):
        data["timed_choice"] = dict(game_state["timed_choice"])
    if (not raw.get("pending_request") and game_state.get("_auto_advancing") is True
            and not game_state.get("_auto_advancing_request_id")):
        # A sole option the shim takes after its reading delay publishes no
        # request: only this flag says the controls on screen are not the
        # decision (Roadwarden's navigation bar under human pacing).
        data["_sole_option_auto_advancing"] = True
    from .act_settle import text_follows_marker
    text_follows = text_follows_marker(game_state)
    if text_follows is not None:
        # An adapter-declared surface whose text comes a moment later: the
        # act settle reads on for it (act_settle.TEXT_FOLLOWS_MAX_SECONDS).
        data["_text_follows"] = text_follows
    screen = raw.get("screen")
    button_screen = None if lifecycle.get("stale_menu_overlay") else screen
    # A click can settle directly on a state read, without a nested wait.
    # Require the drawn title, not a page in the main-menu context.
    if (button_screen and button_screen.get("title_showing") is True
            and not button_screen.get("modal_screens") and not raw.get("pending_request")
            and not (raw.get("context") or {}).get("save_permission")):
        data["_title_controls"] = button_screen.get("buttons")
    pending = raw.get("pending_request")
    if pending:
        pending = public_input_record(pending)
    if lifecycle.get("stale_main_menu_pending"):
        pending = None
    live_interactions_provided = False
    canonical_live_interactions_provided = False
    live_interactions = None
    # A title scrape can precede its canonical frame. Do not mix its
    # buttons with the old scene's identities or availability flags.
    screen_seq = (button_screen or {}).get("_seq")
    frame_seq = game_state.get("_seq")
    newer_title = (lifecycle.get("screen_main_menu_boundary") and button_screen
                   and type(screen_seq) is int and (type(frame_seq) is not int or screen_seq > frame_seq))
    if "interactions" in game_state and not newer_title:
        live_interactions_provided = True
        canonical_live_interactions_provided = True
        live_interactions = game_state["interactions"]
    elif isinstance(button_screen, dict) and "interactions" in button_screen:
        live_interactions_provided = True
        live_interactions = button_screen.get("interactions") or []

    run = run_info(raw, lifecycle, pending)
    stats = run["stats"] if run else None
    if stats:
        summary = stats.get("_summary")
        if summary:
            data["_stats_summary"] = summary
        if stats.get("_suppress_brief"):
            data["_suppress_brief_stats"] = True
        inv_label = stats.get("_inventory_label")
        data["stats"] = {
            k: v for k, v in stats.items()
            if not str(k).startswith("_") and v is not None
        }
        if inv_label:
            data["_inventory_label"] = inv_label
    inv = run["inventory"] if run else None
    if inv:
        if isinstance(inv, list):
            data["inventory"] = _inventory_display_names(inv, with_quantity=True)
        elif isinstance(inv, dict):
            data["inventory"] = inv

    config = raw.get("config")
    if config:
        data["config"] = config

    # Pending: game_state is the canonical source for choice labels
    # and order (the shim's scraper runs the augmenter pipeline every
    # tick, so synthesized items and live sensitivity both flow
    # through).  Fall back to pending when game_state is empty.
    if pending:
        ptype = pending.get("type", "")
        if ptype in ("choice_request", "choices"):
            enriched = dict(pending)
            enriched["button_categories"] = (
                game_state.get("button_categories")
                or (button_screen or {}).get("button_categories")
                or pending.get("button_categories"))
            owns_choices = choice_surface_matches_request(pending, game_state)
            use_live_choice_rows = owns_choices and not _live_choices_duplicate_pending(
                pending,
                game_state,
            )
            if use_live_choice_rows and "choices" in game_state:
                enriched["choices"] = game_state["choices"]
            if use_live_choice_rows and "full_items" in game_state:
                enriched["full_items"] = game_state["full_items"]
            if not owns_choices:
                enriched["interactions"] = decision_interactions(raw)
            elif live_interactions_provided:
                enriched["interactions"] = live_interactions
                has_live_choice_interactions = any(
                    isinstance(interaction, dict)
                    and (
                        interaction.get("source") == "choice"
                        or interaction.get("type") == "choice"
                    )
                    for interaction in (live_interactions or [])
                )
                has_pending_choice_interactions = any(
                    isinstance(interaction, dict)
                    and (
                        interaction.get("source") == "choice"
                        or interaction.get("type") == "choice"
                    )
                    for interaction in (pending.get("interactions") or [])
                )
                if (
                    (canonical_live_interactions_provided or pending.get("interactions"))
                    and not live_interactions
                    and not has_pending_choice_interactions
                    and "choices" not in game_state
                    and "full_items" not in game_state
                ):
                    enriched["choices"] = []
                    enriched["full_items"] = []
                elif (
                    canonical_live_interactions_provided
                    and live_interactions
                    and not has_live_choice_interactions
                    and not has_pending_choice_interactions
                    and "choices" not in game_state
                    and "full_items" not in game_state
                ):
                    enriched["choices"] = []
                    enriched["full_items"] = []
            elif game_state.get("promoted_buttons"):
                enriched["promoted_buttons"] = game_state["promoted_buttons"]
            enriched = enrich_pending_auto_advancing(enriched, raw)
            data["pending"] = _build_pending(enriched)
        elif ptype == "input_request":
            data["pending"] = _build_pending(pending)
            if lifecycle.get("context") == "game_menu":
                data["pending"]["covered"] = True
        data["_pending_raw"] = pending

    # Screen buttons: game_state (post-transform, no ChoiceReturn) >
    # pending.screen_buttons (initial push) > screen.buttons (raw). At an
    # explicit main-menu boundary the separate screen read is newer than the
    # lagging game_state/context pair, so it becomes authoritative.
    button_interactions = [
        it for it in live_interactions or []
        if (it.get("source") == "button"
            or (it.get("source") != "choice" and it.get("type") != "choice"))
    ]
    interaction_lookup = _interaction_lookup(button_interactions)
    if lifecycle.get("screen_main_menu_boundary") and button_screen:
        btn_source = [
            b for b in button_screen.get("buttons", [])
            if "ChoiceReturn" not in b.get("actions", [])
        ]
    elif "screen_buttons" in game_state:
        btn_source = game_state["screen_buttons"]
    elif pending and pending.get("screen_buttons"):
        btn_source = pending["screen_buttons"]
    else:
        raw_btns = button_screen.get("buttons", []) if button_screen else []
        # Filter ChoiceReturn from raw screen (those are shown as choices).
        btn_source = [b for b in raw_btns
                      if "ChoiceReturn" not in b.get("actions", [])]
    def projected_buttons(source):
        # Both ordinary and modal screens use the same availability evidence.
        # Raw indices include disabled widgets, so match by id or unique label.
        buttons = []
        for btn in source or ():
            if item_is_default_focus_chrome(btn) or btn.get("hidden"):
                continue
            label = _button_display_label(btn)
            if not label:
                continue
            if btn.get("id") is not None:
                by_id = [it for it in button_interactions if it.get("id") == btn["id"]]
                interaction = by_id[0] if len(by_id) == 1 else None
            else:
                interaction = interaction_lookup.get((btn.get("screen", ""), label))
            if interaction and interaction.get("hidden"):
                continue
            entry: dict[str, Any] = {"label": label}
            entry.update(_control_operation_metadata(interaction, btn))
            identity = btn.get("id") or (interaction or {}).get("id")
            if identity:
                entry["id"] = identity
            if btn.get("screen"):
                entry["screen"] = btn["screen"]
            if not selectable_row(btn) or (interaction and not selectable_row(interaction)):
                entry["disabled"] = True
            annotation = btn.get("annotation") or (interaction or {}).get("annotation")
            if annotation:
                entry["annotation"] = annotation
            idx = btn.get("index")
            if idx is None and interaction:
                idx = interaction.get("index")
            if idx is not None:
                entry["index"] = idx
            cat = _button_category_value(btn, interaction)
            if cat:
                entry["_category"] = cat
            buttons.append(entry)
        return buttons

    buttons = projected_buttons(btn_source)
    if buttons:
        data["buttons"] = buttons

    # Store interactions for downstream consumers (CLI, MCP).
    if live_interactions_provided:
        data["_interactions"] = _normalize_interaction_disabled(
            live_interactions or [])

    # Capture game-registered button categories from canonical state first,
    # falling back to screen_content for older shim snapshots.
    if game_state.get("button_categories"):
        data["_button_categories"] = game_state["button_categories"]
    elif button_screen and button_screen.get("button_categories"):
        data["_button_categories"] = button_screen["button_categories"]
    elif pending and pending.get("button_categories"):
        data["_button_categories"] = pending["button_categories"]

    # Main-menu pages (About, Help, etc.) have no story-event counterpart.
    # Render their current text without treating gameplay HUD text as narration.
    # Rule D2: the shim publishes this text for the whole main-menu context
    # (before_main_menu, scenes called from the title), not only the title.
    if button_screen and button_screen.get("main_menu") is True:
        if button_screen.get("texts"):
            data["_screen_texts"] = button_screen["texts"]
            data.pop("_screen_text_owners", None)

    # Coverage belongs to the canonical scrape even when screen text scraping
    # is off. Keep covered input ownership, but withdraw covered choice rows.
    overlay, coverage_source = surface_overlay_state(game_state, screen, pending)
    overlay = bool(overlay or lifecycle.get("suspended_game_menu_pending"))
    if overlay:
        ptype = pending.get("type", "") if pending else ""
        # A declared-modal overlay is a full-screen panel: the player sees it
        # INSTEAD of the scene. Record what it covers before the covered menu
        # is dropped, so the response can say so instead of silently
        # presenting a surface with one decision quietly missing.
        modal_tags = _declared_modal_overlay_tags(screen, game_state, pending)
        if lifecycle.get("suspended_game_menu_pending"):
            # Ren'Py's child menu suspends its parent's request; it does not
            # resolve it. Keep bridge ownership intact but expose only the
            # current native menu's controls, just like a covering modal.
            modal_tags = modal_tags or [
                (raw.get("context") or {}).get("current_screen") or "game_menu"]
        if modal_tags:
            data["_modal_overlay_screens"] = modal_tags
            # The agent-facing name of the panel, recorded whether or not it
            # covers a numbered menu.  A refusal aimed at a control on the
            # surface UNDERNEATH has no _hidden_menu to read the name from.
            data["_modal_overlay_panel"] = modal_overlay_panel_name(
                modal_tags, screen)
        # Suppress stale pending choices when an overlay is on top.
        if ptype in ("choice_request", "choices") or lifecycle.get("suspended_game_menu_pending"):
            if modal_tags:
                hidden = _hidden_menu_record(
                    modal_tags, data.get("pending"), pending, screen,
                )
                if hidden:
                    data["_hidden_menu"] = hidden
            data.pop("pending", None)
            data.pop("_pending_raw", None)
        data["_overlay_active"] = True
        # Coverage and panel identity are different facts. The canonical
        # actionable packet need not carry panel instance generations.
        identity_source = screen or coverage_source
        identity_tags = sorted({
            str(tag) for tag in (
                list(identity_source.get("modal_screens") or [])
                + list(identity_source.get("overlay_screens") or [])
            ) if str(tag)
        })
        # The open panel's display name, modal or not, for refusals:
        # only names the game gave its screens, never raw tags, and only the
        # active (non-passive) overlays.
        active_tags = (screen or {}).get("active_overlays")
        if not isinstance(active_tags, list):
            active_tags = identity_tags
        screen_names = (screen or {}).get("screen_names")
        panel_names = list(dict.fromkeys(
            str(screen_names[tag]) for tag in active_tags
            if isinstance(screen_names, dict) and screen_names.get(tag)))
        if panel_names:
            data["_overlay_panel"] = " + ".join(panel_names)
        if identity_tags:
            generations = identity_source.get("overlay_generations") or {}
            data["_overlay_snapshot_identity"] = (
                tuple(identity_tags),
                tuple(sorted(
                    (tag, str(generations[tag]))
                    for tag in identity_tags if tag in generations
                )),
            )
        # Show live screen buttons (post-transform from game_state).
        ov_btn_source = (
            game_state["screen_buttons"] if "screen_buttons" in game_state
            else (screen.get("buttons", []) if screen else []))
        ov_btn_source = [b for b in ov_btn_source or []
                         if not b.get("hidden") and "ChoiceReturn" not in b.get("actions", [])
                         and ("screen_buttons" in game_state or not identity_tags
                              or b.get('screen') in identity_tags)]
        ov_btn_source = list(ov_btn_source)
        for btn in game_state.get("promoted_buttons") or []:
            if (not btn.get("hidden") and btn.get("screen") in identity_tags
                    and not any(b.get("id") == btn.get("id") for b in ov_btn_source if b.get("id"))):
                ov_btn_source.append(btn)
        if not ov_btn_source:
            # A custom modal Return screen may publish interactions without
            # a separate button list. Keep only controls owned by that modal;
            # underlying story choices remain hidden.
            # A menu may itself use a modal screen. Its fresh canonical choice
            # rows already passed the shim's native ownership check; their
            # rendered button copies were deliberately removed from screen_buttons.
            # An older game_state cannot override a newer covering screen.
            screen_seq, state_seq = (screen or {}).get('_seq'), game_state.get('_seq')
            fresh_owned_menu = (
                "screen_buttons" in game_state and canonical_live_interactions_provided
                and type(screen_seq) is int and type(state_seq) is int
                and state_seq > screen_seq
                and not data.get('_hidden_menu') and not modal_tags
                and pending and pending.get('id') == game_state.get('choice_request_id'))
            ov_btn_source = [dict(it, label=it.get("display_label"), category="actions")
                             for it in (live_interactions or [])
                             if not it.get("hidden") and (
                                 (it.get("screen") in identity_tags and it.get("type") == "choice")
                                 or (fresh_owned_menu and it.get("source") == "choice"))]
        data.pop("buttons", None)
        overlay_buttons = projected_buttons(ov_btn_source)
        if overlay_buttons:
            data["buttons"] = overlay_buttons
        # Include text owned by the active modal as context (e.g. a confirm
        # prompt or shop resources).  Registered passive overlays may remain
        # visible behind a modal choice screen.  Their cumulative scrollback
        # is delivered chronologically from drainable screen_content events;
        # copying it here as modal context renders the same block a second
        # time and moves it after later narration.
        if screen:
            ov_texts = _modal_overlay_context_texts(screen)
            if ov_texts:
                data["_screen_texts"] = ov_texts
                data.pop("_screen_text_owners", None)

    if not data.get("pending") and not data.get("_overlay_active"):
        live_pending = _pending_from_choice_interactions(
            live_interactions or [])
        if live_pending:
            live_choices = [row for row in live_interactions or []
                            if _interaction_is_story_choice_candidate(row)
                            and not row.get("caption") and not row.get("disabled")]
            if len(live_choices) == 1 and live_choices[0].get("_auto_advancing") is True:
                live_pending["_auto_advancing"] = True
            live_pending["button_categories"] = data.get("_button_categories")
            # Read from screen buttons, not published by a menu: the screen's
            # other buttons are still live beside it (PresentedSurface).
            live_pending["_screen_choices"] = True
            if canonical_live_interactions_provided:
                # Which publication these rows came from: binding them later
                # needs the same publication, not merely the same labels.
                for key, name in (("_seq", "_rows_seq"), ("choice_request_id", "_rows_request_id")):
                    if game_state.get(key) is not None:
                        live_pending[name] = game_state[key]
            data["pending"] = _build_pending(live_pending)
            data["_pending_raw"] = live_pending

    # Drop screen buttons that duplicate a pending choice. A `call screen`
    # choice screen (plain Return() buttons) records each option as both a
    # choice-category screen button AND — once a pending choice block is
    # built or synthesized above — a pending choice, so without this the
    # same option renders twice (choices 1-N, then phantom buttons N+1..)
    # and act(N) ranges inflate. Runs after both pending paths so it covers
    # the synthesized case too. Skipped under overlay (pending is popped).
    _pending_block = data.get("pending")
    if (isinstance(_pending_block, dict)
            and _pending_block.get("type") == "choice"
            and data.get("buttons")):
        # Drop only buttons that are choice DUPLICATES: in the "choices"
        # category (call-screen Return() buttons the shim tags that way;
        # raw-screen ChoiceReturn buttons are already filtered upstream). A
        # coincidental same-label button in another category (topics/nav/
        # info) is a real action and is kept, so numbered_button_count /
        # act(N) range stay correct.
        _choices = _pending_block.get("choices") or []
        if _choices:
            _deduped = [b for b in data["buttons"] if not _repeats_pending_choice(b, _choices)]
            if len(_deduped) != len(data["buttons"]):
                if _deduped:
                    data["buttons"] = _deduped
                else:
                    data.pop("buttons", None)

    _align_pending_button_indices(data)
    return data


def _align_pending_button_indices(data: dict) -> None:
    """Use the resolver's full button list, even for a partial interaction list."""
    pending = data.get("pending") or {}
    if pending.get("type") != "choice" or not data.get("buttons"):
        return
    categories = data.get("_button_categories")
    if categories:
        pending["_button_categories"] = categories
    projected = _button_display_projection(
        data["buttons"], categories, pending_numbered_choice_count(pending))
    controls = [(category, item) for category, items in projected.items() for item in items]
    for action in pending.get("actions") or []:
        if not action.get("category"):
            continue  # Promoted actions are addressed by label, not number.
        matches = [(category, item) for category, item in controls
                   if (item.get("id") == action["id"] if action.get("id") and item.get("id")
                       else item.get("label") == action.get("label"))]
        action.pop("index", None)
        if len(matches) == 1:
            category, control = matches[0]
            action["category"] = category
            if control.get("disabled"):
                action["disabled"] = True
            if not item_is_disabled(action) and control.get("display_index") is not None:
                action["index"] = control["display_index"]


def _declared_modal_overlay_tags(*sources: dict | None) -> list:
    """Modal-presentation overlay tags shown, in panel order, first source wins.

    ``modal_overlay_screens`` is additive: a shim or mod that never declares
    one emits nothing, and every caller here degrades to the pre-existing
    layered presentation.
    """
    for source in sources:
        if not isinstance(source, dict):
            continue
        tags = []
        for raw in source.get("modal_overlay_screens") or []:
            tag = str(raw)
            if tag and tag not in tags:
                tags.append(tag)
        if tags:
            return tags
    return []


def modal_overlay_panel_name(tags: list, screen: dict | None) -> str:
    """The name to call the panel in agent-facing prose."""
    names = (screen or {}).get("screen_names")
    labelled = []
    for tag in tags:
        display = names.get(tag) if isinstance(names, dict) else None
        labelled.append(str(display) if display else str(tag))
    return " + ".join(labelled)


def _hidden_menu_record(
    tags: list,
    structured_pending: dict | None,
    raw_pending: dict | None,
    screen: dict | None,
) -> dict | None:
    """Describe the scene menu a modal panel is covering.

    The count is the number the menu WOULD have consumed, so the note and the
    restored numbering after the panel closes agree.
    """
    source = structured_pending or raw_pending
    count = pending_numbered_choice_count(source)
    labels = []
    disabled_count = 0
    for item in (
        (source or {}).get("choices") or (source or {}).get("full_items") or []
    ):
        if isinstance(item, dict):
            if item.get("caption") or item.get("is_caption"):
                continue
            if item.get("disabled") or item.get("is_disabled"):
                disabled_count += 1
                continue
            label = str(item.get("label") or "").strip()
        else:
            label = str(item).strip()
        if label and label not in labels:
            labels.append(label)
    if not count and not labels and not disabled_count:
        return None
    record = {
        "screens": list(tags),
        "panel": modal_overlay_panel_name(tags, screen),
        "count": count,
        "labels": labels,
    }
    if not count and disabled_count:
        record["disabled_count"] = disabled_count
    return record


def hidden_menu_note(data: dict | None) -> str:
    """One line telling the agent a decision exists behind the open panel."""
    hidden = (data or {}).get("_hidden_menu")
    if not isinstance(hidden, dict):
        return ""
    panel = str(hidden.get("panel") or "the panel")
    count = hidden.get("count")
    if count == 0 and hidden.get("disabled_count", 0) > 0:
        return "Underlying menu hidden behind {}: no selectable choices".format(panel)
    if not isinstance(count, int) or count <= 0:
        return ""
    return (
        "Underlying menu hidden behind {}: {} choice{} "
        "(close the panel to act)".format(
            panel, count, "" if count == 1 else "s")
    )


def _modal_overlay_panel_texts(screen: dict) -> list:
    """Rows owned by the declared-modal panels, in panel order.

    A modal panel replaces the scene, so its body is the story text — the map
    and HUD rows still in the raw scrape are underneath it and are not what
    the player is reading.
    """
    tags = _declared_modal_overlay_tags(screen)
    by_screen = screen.get("overlay_texts_by_screen")
    if not tags or not isinstance(by_screen, dict):
        return []
    rows: list = []
    for tag in tags:
        raw_rows = by_screen.get(tag)
        if not isinstance(raw_rows, list):
            continue
        rows.extend(raw_rows)
    return rows


def _modal_overlay_context_texts(screen: dict) -> list:
    """Return visible text owned by the active blocking/modal layer.

    ``overlay_texts_by_screen`` identifies rows contributed by registered
    overlays.  A passive terminal can stay visible behind an unrelated modal
    choice screen, so those rows must be subtracted from the flattened
    ``texts`` scrape unless that contributor is itself the active modal.
    Older shims without contributor provenance retain the legacy fallback.
    """
    panel_rows = _modal_overlay_panel_texts(screen)
    if panel_rows:
        return panel_rows
    texts = list(screen.get("texts") or [])
    overlay_active = bool(screen.get("overlay_active"))
    modal_screens = {
        str(tag) for tag in (screen.get("modal_screens") or []) if str(tag)
    }
    raw_by_screen = screen.get("overlay_texts_by_screen")

    if not modal_screens or not isinstance(raw_by_screen, dict):
        return (
            list(screen.get("overlay_texts") or texts)
            if overlay_active else texts
        )

    passive_rows: dict[str, int] = {}
    modal_rows: list = []
    for raw_tag, raw_rows in raw_by_screen.items():
        tag = str(raw_tag)
        rows = list(raw_rows or []) if isinstance(raw_rows, list) else []
        if tag in modal_screens:
            modal_rows.extend(rows)
            continue
        for row in rows:
            key = str(row)
            passive_rows[key] = passive_rows.get(key, 0) + 1

    owned = []
    for row in texts:
        key = str(row)
        remaining = passive_rows.get(key, 0)
        if remaining:
            passive_rows[key] = remaining - 1
            continue
        owned.append(row)
    for row in modal_rows:
        if row not in owned:
            owned.append(row)
    return owned


def categorize_buttons(buttons: list[dict]) -> dict[str, list[str]]:
    """Group buttons by category (topics, navigation, info, etc.).

    Returns a dict of category -> list of labels. If a button has a
    ``_category`` field (set by game-specific screen transforms), that
    is used directly. Otherwise falls back to action-based heuristics
    via _categorize_button().
    """
    by_cat: dict[str, list[str]] = {}
    for b in buttons:
        if item_is_default_focus_chrome(b):
            continue
        cat = _button_category_value(b) or _categorize_button(b)
        if cat is None:
            continue
        label = _button_display_label(b)
        if not label.strip():
            continue
        label += _control_description_suffix(b)
        if b.get("disabled"):
            label = _mark_disabled(label)
        by_cat.setdefault(cat, []).append(label)
    return by_cat


def categorize_buttons_indexed(buttons: list[dict]) -> dict[str, list[dict]]:
    """Like categorize_buttons but preserves each button's shim index.

    Returns {category: [{"label", "index", "disabled"}, ...]}. The raw
    index is preserved for diagnostics/fallbacks; rendering assigns separate
    display indices for visible clickable rows.
    """
    by_cat: dict[str, list[dict]] = {}
    for flat_idx, b in enumerate(buttons, 1):
        if item_is_default_focus_chrome(b):
            continue
        cat = _button_category_value(b) or _categorize_button(b)
        if cat is None:
            continue
        label = _button_display_label(b)
        if not label.strip():
            continue
        # Use the button's own index if present, else its position in
        # the input list (post-transform).
        idx = b.get("index", flat_idx)
        entry = {
            "label": label,
            "index": idx,
            "disabled": bool(b.get("disabled")),
        }
        entry.update(_control_operation_metadata(b))
        if b.get("id"):
            entry["id"] = b["id"]
        if b.get("annotation"):
            entry["annotation"] = b["annotation"]
        by_cat.setdefault(cat, []).append(entry)
    return by_cat


def _ordered_categories(categories: Iterable[str], extra_categories: dict[str, dict] | None = None) -> list[str]:
    """Return formatter category order with unknown categories inserted sensibly."""
    _meta, order = get_category_meta(extra_categories)
    order = list(order)
    insert_idx = order.index("navigation") if "navigation" in order else len(order)
    for cat in categories:
        if cat not in order:
            order.insert(insert_idx, cat)
            insert_idx += 1
    if "raw_item_actions" in order:
        order.remove("raw_item_actions")
        raw_idx = order.index("navigation") if "navigation" in order else len(order)
        order.insert(raw_idx, "raw_item_actions")
    seen = set()
    return [cat for cat in order if not (cat in seen or seen.add(cat))]


def _numbered_category(cat: str, meta: dict[str, tuple]) -> bool:
    """Return whether this category renders numeric action targets."""
    if cat == "info":
        return False
    _header, _hint, compact = meta.get(cat, (cat.upper(), None, False))
    return not compact


def interaction_is_control(row: Any) -> bool:
    """Is this interaction row a control the agent is offered?

    What the formatter lists as one: a number, or its label in a compact
    category (navigation). Not a hidden, promoted, quick-menu chrome,
    information (a NullAction title), disabled or caption row.
    """
    if (not isinstance(row, dict) or row.get("hidden") or row.get("promoted")
            or item_is_default_focus_chrome(row)):
        return False
    return (_interaction_category(row) != "info"
            and not item_is_disabled(row) and not row.get("caption") and not row.get("is_caption"))


def interaction_is_numbered_control(row: Any, categories: dict | None = None) -> bool:
    """A control the formatter numbers (a selectable decision), not a compact
    category's label such as navigation."""
    if not interaction_is_control(row):
        return False
    meta, _ = get_category_meta(categories)
    return _numbered_category(_interaction_category(row), meta)


def _number_control_rows(rows, field="index", start=1, preserve=False):
    """The sole allocator of public control numbers, after visibility filtering."""
    result = []
    number = start
    for item, eligible in rows:
        row = dict(item)
        if eligible and not item_is_disabled(row) and not row.get("caption"):
            row[field] = row.get(field, number) if preserve else number
            if row[field] is None:
                row[field] = number
            number += 1
        else:
            row[field] = None
        result.append(row)
    return result


def _with_display_indices(by_cat, extra_categories=None):
    """Project ordered category rows using the same allocator as choices."""
    meta, _ = get_category_meta(extra_categories)
    ordered = _ordered_categories(by_cat.keys(), extra_categories)
    flattened = [(cat, item) for cat in ordered for item in by_cat.get(cat, [])]
    rows = _number_control_rows([
        (item if isinstance(item, dict) else {"label": item}, _numbered_category(cat, meta))
        for cat, item in flattened], field="display_index", preserve=True)
    out = {}
    for (cat, _), row in zip(flattened, rows):
        out.setdefault(cat, []).append(row)
    return out


def button_label_for_display_index(
    buttons: list[dict],
    idx: int | None,
    extra_categories: dict[str, dict] | None = None,
    display_index_offset: int = 0,
) -> str | None:
    """Return the label shown for a visible button display index."""
    item = button_for_display_index(buttons, idx, extra_categories, display_index_offset)
    return (str(item.get("label", "")).strip() or None) if item else None


def _button_display_projection(buttons, extra_categories=None, display_index_offset=0):
    """Project the complete button surface before selecting or hiding rows."""
    cats = _with_display_indices(categorize_buttons_indexed(buttons), extra_categories)
    return _apply_display_index_offset(cats, display_index_offset)


class PresentedSurface:
    """One allocation shared by pending, buttons, JSON and numeric act.

    Pending-listed controls are removed before allocating the button section.
    Mod-promoted label-only actions and compact categories consume no number.
    Renderers select sections of these rows; they never reconstruct numbering.
    """
    def __init__(self, data):
        pending = data.get('pending')
        if data.get('_overlay_active') and pending and pending.get('type') != 'input':
            pending = None
        self.pending = dict(pending) if pending else None
        self.covered = bool(data.get('_overlay_active') or (pending or {}).get('covered'))
        self.screen_choices = bool((data.get('_pending_raw') or {}).get('_screen_choices'))
        extra = data.get('_button_categories') or (pending or {}).get('_button_categories')
        self.categories = extra
        meta, _ = get_category_meta(extra)
        specs = []
        if pending:
            # The auto-advance hint never changes numbering: a number seen
            # while the hint was off must bind the same control when it
            # flickers on (test_hint_only_updates_preserve_..._number_binding).
            for row in pending.get('choices') or []:
                if not _is_suppressed_pending_choice(row):
                    if not isinstance(row, dict):
                        row = {'label': str(row)}
                    specs.append(('pending', 'choice', None, row, True))
            for row in pending.get('actions') or []:
                if _is_suppressed_pending_action(row) or not str(row.get('label') or '').strip():
                    continue
                category = row.get('category')
                specs.append(('pending', 'button', category, row,
                              bool(category) and _numbered_category(category, meta)))
        buttons = _buttons_not_in_pending_actions(data.get('buttons') or [], pending or {})
        buckets = categorize_buttons_indexed(buttons)
        for category in _ordered_categories(buckets, extra):
            specs.extend(('buttons', 'button', category, row, _numbered_category(category, meta))
                         for row in buckets.get(category, []))
        allocated = _number_control_rows((row, eligible) for _, _, _, row, eligible in specs)
        self.buttons, self.rows = {}, []
        if self.pending:
            for key in ('choices', 'actions'):
                if key in self.pending:
                    self.pending[key] = []
        for (section, source, category, original, _), row in zip(specs, allocated):
            number = row['index']
            if section == 'pending':
                self.pending['choices' if source == 'choice' else 'actions'].append(row)
            else:
                # Keep the engine ordinal separate from the public number.
                row['index'] = original.get('index')
                row['display_index'] = number
                self.buttons.setdefault(category, []).append(row)
            if number is not None:
                self.rows.append((section, category, dict(row, number=number, source=source, section=section)))

    def visible_sections(self, full=False):
        """Compact state and wait share the same actionable sections.

        A native menu owns the turn and hides other buttons; choices read from
        a screen's own buttons do not (Echoes: the map hid KIT/LOG, which a
        native room menu lists under OTHER).
        """
        sections = {'pending'} if self.pending else set()
        if (full or self.covered or self.screen_choices
                or not _pending_owns_story_interaction(self.pending)):
            sections.add('buttons')
        return sections

    def controls_for(self, rendered):
        cats = rendered.get('_buttons_categorized')
        rows = [dict(row) for section, category, row in self.rows
                if rendered.get(section) and (section != 'buttons' or cats is None or category in cats)]
        return _checked_presented_controls(rows)


def _checked_presented_controls(rows):
    seen = set()
    for row in rows:
        number = row.get('number')
        if type(number) is not int or number < 1 or number in seen:
            raise ValueError('Ambiguous presented control number')
        seen.add(number)
    return rows


def presented_controls(data, rendered):
    """Read the exact projection returned by a renderer, without merging tables."""
    if 'controls' in rendered:
        return _checked_presented_controls([dict(row) for row in rendered['controls']
            if rendered.get(row.get('section', 'pending' if row.get('source') == 'choice' else 'buttons'))])
    return PresentedSurface(data).controls_for(rendered)


def button_for_display_index(buttons, idx, extra_categories=None, display_index_offset=0):
    """Return the complete control behind a rendered number, preserving identity."""
    if idx is None:
        return None
    cats = _button_display_projection(buttons, extra_categories, display_index_offset)
    for items in cats.values():
        for item in items:
            if isinstance(item, dict) and item.get("display_index") == idx:
                return item
    return None


def numbered_button_count(
    buttons: list[dict] | None,
    extra_categories: dict[str, dict] | None = None,
) -> int:
    """How many buttons render with an agent-visible number.

    Disabled/info/compact-category rows don't get a number, so this is the
    button half of the visible-index range used to detect out-of-range acts.
    """
    if not buttons:
        return 0
    cats = _button_display_projection(buttons, extra_categories)
    return sum(
        1
        for items in cats.values()
        for item in items
        if isinstance(item, dict) and item.get("display_index") is not None
    )


def format_categorized_buttons(
    by_cat: dict[str, list],
    extra_categories: dict[str, dict] | None = None,
    folded: dict[str, str] | None = None,
) -> str:
    """Render categorized buttons as text with headers and numbering.

    Accepts either {cat: [label_string]} (legacy — uses a continuous
    local counter) or {cat: [{"label", "index", "disabled"}]}. Dict entries
    render with contiguous visible display indices.

    ``folded`` marks closed sections (sections.present_sections): a
    ``{"title", "lines"}`` mapping renders the title's closed header and those
    lines instead of the rows; ``{"title", "rows": True}`` renders the closed
    header over the rows (the sections tool); "changed" marks a closed section shown in
    full because it changed.
    """
    by_cat = {cat: [render_game_fields(item) if isinstance(item, dict)
                    else render_game_label(item) for item in items]
              for cat, items in by_cat.items()}
    meta, _base_order = get_category_meta(extra_categories)
    by_cat = _with_display_indices(by_cat, extra_categories)
    order = _ordered_categories(by_cat.keys(), extra_categories)

    blocks = []
    num = 1  # Only used in legacy mode.
    for cat in order:
        items = by_cat.get(cat)
        if not items:
            continue
        cat_meta = meta.get(cat, (cat.upper(), None, False))
        header, _hint, compact = cat_meta
        fold = (folded or {}).get(cat)
        if isinstance(fold, dict) and not fold.get("rows"):
            blocks.append("\n".join([f"--- {fold['title']} (closed) ---", *fold["lines"]]))
            continue
        if isinstance(fold, dict):
            lines = [f"--- {fold['title']} (closed) ---"]
        else:
            suffix = " (closed; changed)" if fold == "changed" else ""
            lines = [f"--- {render_game_label(header)}{suffix} ---"]
        if compact:
            _labels = []
            for item in items:
                if isinstance(item, dict):
                    label = item["label"]
                    if item.get("annotation"):
                        label = f"{label} \u2014 {item['annotation']}"
                    label += _control_description_suffix(item)
                    if item.get("disabled"):
                        label = _mark_disabled(label)
                    _labels.append(label)
                else:
                    _labels.append(item)
            lines.append("  " + "  |  ".join(_labels))
        elif cat == "info":
            # A fixed marker: a game label such as "2: Give Ada..." must not
            # read as the numbered control 2.
            for item in items:
                label = item["label"] + _control_description_suffix(item) if isinstance(item, dict) else item
                lines.append(f"  | {label}")
        else:
            for item in items:
                if isinstance(item, dict):
                    label = item["label"]
                    ann = (f" \u2014 {item['annotation']}" if item.get("annotation") else "") + _control_description_suffix(item)
                    idx = item.get("display_index")
                    if item.get("disabled"):
                        lines.append(f"  -: {_mark_disabled(label)}{ann}")
                    elif idx is None:
                        lines.append(f"  -: {label}{ann}")  # disabled/unclickable
                    else:
                        lines.append(f"  {idx}: {label}{ann}")
                else:
                    lines.append(f"  {num}: {item}")
                    num += 1
        if cat in ("adjustments", "drags"):
            lines.append(category_hint(meta[cat][1]))
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) if blocks else ""




def pending_numbered_choice_count(pending: dict | None) -> int:
    """Number of choices that consumed an agent-visible number.

    The single source of truth for the choice/button display boundary,
    used by the renderer (button offset) and the act resolver. Naming-
    agnostic across pending shapes so a caller can't slip disabled/caption
    rows into the count:
      * structured (post _build_pending): ``index`` (None = unnumbered),
        ``disabled``, ``caption``.
      * raw bridge / synthesized pending: ``is_disabled`` / ``is_caption``;
        plain-string entries are enabled.
    Counts ``choices`` when present, else falls back to ``full_items``.
    """
    pending = pending or {}
    source = pending.get("choices") or pending.get("full_items") or []
    n = 0
    for c in source:
        if _is_suppressed_pending_choice(c):
            continue
        if not isinstance(c, dict):
            n += 1  # plain string choice = enabled
            continue
        if c.get("disabled") or c.get("is_disabled"):
            continue
        if c.get("caption") or c.get("is_caption"):
            continue
        # Structured entries carry an explicit index; None means it
        # didn't consume an agent-visible number. Absent key (raw) is fine.
        if c.get("index", "_absent") is None:
            continue
        n += 1
    return n


def _buttons_not_in_pending_actions(buttons: list, pending: dict) -> list:
    """Drop the buttons the pending block lists as actions (by id, else label)."""
    listed_ids: set[str] = set()
    listed_labels: set[str] = set()
    unidentified_labels: set[str] = set()
    for action in (pending or {}).get("actions") or []:
        if not isinstance(action, dict):
            continue
        if action.get("id") is not None:
            listed_ids.add(str(action["id"]))
        label = str(action.get("label") or "").strip().lower()
        if label:
            listed_labels.add(label)
            if action.get("id") is None:
                unidentified_labels.add(label)
    if not listed_ids and not listed_labels:
        return buttons
    kept = []
    for btn in buttons:
        if not isinstance(btn, dict):
            kept.append(btn)
            continue
        bid = btn.get("id")
        if bid is not None and str(bid) in listed_ids:
            continue
        # Different explicit identities remain different controls even when
        # their displayed labels happen to match. Legacy rows may lack IDs.
        label_fallback = listed_labels if bid is None else unidentified_labels
        if str(_button_display_label(btn) or "").strip().lower() in label_fallback:
            continue
        kept.append(btn)
    return kept


def format_state_text(
    data: dict,
    verbose: bool = False,
    fmt: str = "text",
    *,
    include_details: bool = True,
    footer_only: bool = False,
    anomalies: str = "errors",
) -> dict:
    """Format structured state data, attaching any anomaly note.

    ``footer_only`` is the view an action result returns: screen text,
    controls and the summary footer, without state's own JSON status line
    or pacing guidance. No render lists stats, inventory or the bridge
    config; the info tool reads the game's information.
    """
    surface = PresentedSurface(data)
    projected = dict(data, pending=surface.pending, _button_categories=surface.categories)
    if data.get("_screen_texts") and surface.pending:
        projected["_screen_texts"] = [text for text in data["_screen_texts"]
                                      if not _is_pending_input_prompt_echo(text, surface.pending)]
    result = _attach_anomaly_note(
        _format_state_text_core(
            projected, verbose, fmt, include_details=include_details,
            footer_only=footer_only, surface=surface),
        data,
        anomalies,
    )
    # Every composed state carries its controls, an empty view too: the key
    # proves a completed state read (the MCP cancellation barrier needs it).
    result['controls'] = surface.controls_for(result)
    if isinstance(data.get("operator_policy"), dict):
        result["operator_policy"] = dict(data["operator_policy"])
    copy_visual_view(result, data)
    result = _attach_playback_status(result, data, fmt)
    if not footer_only and not result.get("pacing_guidance") and not data.get("pending"):
        from .action_surface import line_awaits_click
        if line_awaits_click(data.get("playback_status")):
            # The game holds its line for a click: say so as wait() does,
            # not only "status: playing". An action's footer
            # view stays quiet (owner decision).
            result["pacing_guidance"] = "Auto-advance is off; call {} to continue.".format(
                tool_ref("advance"))
    return _attach_input_controls(result, data)


def state_status_line(data: dict) -> str:
    """The status line state shows: the game mod's one-line summary (e.g.
    "Day 3 | 12h before dusk | Scholar, HP 3/4 | Food: hungry"), as act and
    wait end with it; empty without one. The stats themselves are info's."""
    summary = data.get("_stats_summary")
    return render_game_label(summary) if summary else ""


_QUIET_GAME_STATUSES = frozenset({
    "waiting_for_input", "running", "idle", "playing", "menu", "setup", "screen_actions",
    "blocked_on_choice", "blocked_on_input",
})


def state_game_status(data: dict, verbose: bool) -> str | None:
    """The game's lifecycle value state text shows, or None.

    Brief text shows ``status: <value>`` only when it has no status line
    and nothing to act on. Full text shows it when there's no pending choice
    (redundant with CHOICE REQUIRED header) and no overlay active (redundant
    with overlay buttons), unless a routine value sits beside buttons.
    Still useful for advancing, left_to_title, or input_request.
    """
    status = data.get("_effective_status", data.get("status", "unknown"))
    if not verbose:
        if (state_status_line(data) or data.get("_stats_summary") or data.get("_suppress_brief_stats")
                or data.get("pending")
                or any(not b.get("disabled") for b in data.get("buttons") or [])):
            return None
        return status
    if data.get("pending") or data.get("_overlay_active", False):
        return None
    if status not in _QUIET_GAME_STATUSES or not data.get("buttons"):
        return status
    return None


def _quiet_button_categories(cats: dict, fmt: str) -> dict:
    """Quiet is text without navigation and info, for state as for wait."""
    if fmt != "quiet":
        return cats
    return {k: v for k, v in cats.items() if k not in ("navigation", "info")}


def _format_state_text_core(
    data: dict,
    verbose: bool = False,
    fmt: str = "text",
    *,
    include_details: bool = True,
    footer_only: bool = False,
    surface=None,
) -> dict:
    """Format structured state data for agents."""
    if data.get("reservation_ended"):
        return {"status": "ended", "stream_closed": True, "reservation_ended": True,
                "text": "Reservation ended. No live controls remain.", "controls": []}
    if data.get("stream_closed"):
        process = data.get("process") or "unconfirmed"
        return {"status": "ended", "stream_closed": True, "process": process,
                "text": "Game closed (process {}). No live controls remain.".format(process),
                "controls": []}
    if fmt == "json":
        # Return structured data directly.
        out = dict(data)
        effective_status = out.pop("_effective_status", None)
        out.pop("_suppress_brief_stats", None)
        # Game information is the info tool's; the status line stays.
        for key in ("stats", "inventory", "config"):
            out.pop(key, None)
        # Public JSON must retain screen context when internal keys are stripped.
        if out.get("_screen_texts"):
            out["screen_text"] = list(out["_screen_texts"])
        if effective_status is not None:
            raw_status = out.get("status")
            if raw_status != effective_status:
                out["_raw_status"] = raw_status
            out["status"] = effective_status
        btns = out.pop("buttons", None)
        if btns and surface is not None:
            # The same residual summary wait JSON gives: rows pending.actions
            # lists are not repeated, and each row reads as text shows it.
            if surface.buttons:
                out["buttons"] = _json_button_summary(surface.buttons)
                out["_buttons_categorized"] = surface.buttons
        elif btns:
            out["buttons"] = categorize_buttons(btns)
        if not verbose and not footer_only and state_status_line(data):
            # The line brief text shows; friendly JSON's status (result_json).
            out["_status_line"] = state_status_line(data)
        if state_game_status(data, verbose):
            # The lifecycle value text shows; friendly JSON's game_status.
            out["_game_status"] = state_game_status(data, verbose)
        return out
    if not verbose:
        brief_str = state_status_line(data)
        if state_game_status(data, verbose):
            brief_str = f"status: {state_game_status(data, verbose)}"
        out: dict[str, Any] = {}
        if include_details and data.get("_screen_texts"):
            out["screen_text"] = "\n".join(render_game_text(text) for text in data["_screen_texts"])
        if brief_str:
            out["brief"] = brief_str
        pending = data.get("pending")
        if pending:
            out["pending"] = format_pending_text(pending)
            if isinstance(data.get("_pending_raw"), dict):
                out["_pending_raw"] = data["_pending_raw"]
            if isinstance(presentation_snapshot(data), dict):
                copy_presentation(out, data)
        note = hidden_menu_note(data)
        if note:
            out["overlay_note"] = note
        buttons = data.get("buttons")
        if buttons and 'buttons' in surface.visible_sections():
            cats = _quiet_button_categories(surface.buttons, fmt)
            if cats:
                out["buttons"] = format_categorized_buttons(
                    cats, data.get("_button_categories"))
                out["_buttons_categorized"] = cats
        return out

    pending = data.get("pending")
    out: dict[str, Any] = {}
    if not footer_only and state_game_status(data, verbose):
        # An action's footer view (load, back, the advance recovery) shows
        # screen text, controls and the summary line, not the lifecycle value.
        out["status"] = state_game_status(data, verbose)
    # Overlay screen texts (post-transform context like shop resources).
    screen_texts = data.get("_screen_texts")
    if screen_texts:
        out["text"] = "\n".join(render_game_text(text) for text in screen_texts)
    note = hidden_menu_note(data)
    if note:
        out["overlay_note"] = note
    if pending:
        out["pending"] = format_pending_text(pending)
        if isinstance(data.get("_pending_raw"), dict):
            out["_pending_raw"] = data["_pending_raw"]
        if isinstance(presentation_snapshot(data), dict):
            copy_presentation(out, data)
    buttons = data.get("buttons")
    extra_cats = data.get("_button_categories")
    if buttons:
        cats = _quiet_button_categories(surface.buttons, fmt)
        if cats:
            formatted = format_categorized_buttons(cats, extra_cats)
            if formatted:
                out["buttons"] = formatted
            out["_buttons_categorized"] = cats
    # The footer is the game mod's one-line summary, as act and wait end
    # with it. Stats, inventory and the bridge config are not repeated in
    # replies: the info tool reads the game's information.
    summary = data.get("_stats_summary")
    if summary:
        out["_footer"] = "  " + render_game_label(summary)
    return out


def _inventory_item_parts(item: Any) -> tuple[str, Any]:
    """(name, quantity) for any item shape a shim or mod may send: a dict
    with name/label and quantity/count, a (name, quantity) pair, or a bare
    value. Quantity is None when the item carries none."""
    quantity = None
    if isinstance(item, dict):
        name = item.get("name") or item.get("label")
        quantity = item.get("quantity", item.get("count"))
    elif isinstance(item, (list, tuple)) and len(item) == 2 and not isinstance(item[0], (list, tuple, dict)):
        name, quantity = item
    else:
        name = item
    name = str(name).strip() if name is not None else ""
    return name, quantity


def _inventory_item_label(item: Any) -> str | None:
    """Display label for one held item, or None when it is not held.

    A quantity other than 1 is shown ("Potion x5"); a zero or negative
    quantity means the game tracks the item but the player has none.
    """
    name, quantity = _inventory_item_parts(item)
    if not name:
        return None
    if isinstance(quantity, bool) or not isinstance(quantity, (int, float)):
        return name
    if quantity <= 0:
        return None
    if quantity == 1:
        return name
    return "{} x{}".format(name, int(quantity) if float(quantity).is_integer() else quantity)


def _inventory_rows(value: Any) -> list:
    if isinstance(value, dict):
        value = value.get("current")
    return value if isinstance(value, list) else []


def _inventory_totals(items: Any) -> dict[str, float | int | None]:
    """Totals by displayed name; metadata changes must not imply acquisition."""
    import math
    totals: dict[str, float | int | None] = {}
    for item in _inventory_rows(items):
        name, quantity = _inventory_item_parts(item)
        if not name:
            continue
        # A bare named item represents one occurrence. Explicit malformed
        # quantities carry no arithmetic meaning; never invent a direction.
        quantity = 1 if quantity is None else quantity
        if (isinstance(quantity, bool) or not isinstance(quantity, (int, float))
                or (isinstance(quantity, float) and not math.isfinite(quantity)) or quantity < 0):
            totals[name] = None
        elif totals.get(name, 0) is not None:
            totals[name] = totals.get(name, 0) + quantity
    return totals


def _is_restored_inventory(event: dict) -> bool:
    """A full snapshot that restates the inventory rather than changing it.

    A load restarts the shim's delta baseline, so it publishes the whole
    inventory again (``baseline``); the bridge also marks a snapshot that
    repeats the last published items (baseline_unchanged).
    """
    return event.get("changed") is None and (
        event.get("baseline_unchanged") is True or event.get("baseline") is True)


def _inventory_unchanged_snapshot(events: list[dict]) -> bool:
    """Do these events end on a restated inventory with no change after it?

    A restored list is the current inventory, not an update (a
    restored list read as gained); a delta after it makes the batch an
    update, of that delta alone (_inventory_status_labels).
    """
    snapshots = [index for index, event in enumerate(events) if event.get("changed") is None]
    return bool(snapshots) and _is_restored_inventory(events[snapshots[-1]]) and all(
        event.get("changed") is None for event in events[snapshots[-1]:])


def _inventory_status_labels(events: list[dict]) -> list[str]:
    """Net inventory events once, preserving truthful counts and direction.

    The wire delta removes the old whole row and adds its replacement. Sum
    those quantities, including duplicate names, rather than treating the
    replacement as an acquisition. No item identity is inferred from order.
    A restored list followed by real changes lists only those changes: the
    restored items did not change.
    """
    facts: dict[str, dict] = {}
    restored = False
    for event in events:
        changed = event.get("changed")
        current = event.get("items", event.get("inventory"))
        if changed is None:
            facts = {name: {"current": count, "delta": None, "incremental": False}
                     for name, count in _inventory_totals(current).items()}
            restored = _is_restored_inventory(event)
            continue
        added, removed = _inventory_totals(changed), _inventory_totals(event.get("removed"))
        snapshot = _inventory_totals(current) if current is not None else None
        for name in dict.fromkeys(list(added) + list(removed)):
            fact = facts.setdefault(name, {"current": None, "delta": 0, "incremental": True})
            if not fact["incremental"]:
                fact.update(delta=0, incremental=True)
            up, down = added.get(name, 0), removed.get(name, 0)
            delta = up - down if up is not None and down is not None else None
            fact["delta"] = (fact["delta"] + delta
                             if fact["delta"] is not None and delta is not None else None)
            if snapshot is not None:
                fact["current"] = snapshot.get(name, 0)
            elif fact["current"] is not None and delta is not None:
                fact["current"] += delta
    changes_only = restored and any(fact["incremental"] for fact in facts.values())
    output = []
    for name, fact in facts.items():
        count, delta = fact["current"], fact["delta"]
        if count == 0 and not delta:
            continue  # An item acquired and exhausted within this batch.
        if changes_only and not fact["incremental"]:
            continue
        removed = count == 0
        label = name
        if count is not None and count > 0 and count != 1:
            label += " x" + display_number(count)
        if fact["incremental"]:
            suffix = display_number(delta, signed=True) if delta is not None and delta else "updated"
            if removed:
                suffix = "removed" + (", " + suffix if suffix != "updated" else "")
            label += " (" + suffix + ")"
        output.append(label)
    return output


def _inventory_display_names(inv: Any, with_quantity: bool = False) -> list[str]:
    """Item names from either inventory shape (list, or dict['current']).

    *with_quantity* is for showing what is held: quantities are included
    and zero-quantity rows dropped. Without it, bare names are returned for
    matching one inventory event against another.
    """
    items = inv
    if isinstance(inv, dict):
        items = inv.get("current")
    if not isinstance(items, list):
        return []
    names = []
    for item in items:
        if with_quantity:
            name = _inventory_item_label(item)
        else:
            name = _inventory_item_parts(item)[0]
        if name:
            names.append(name)
    return names


# ---------------------------------------------------------------------------
# Event formatting (CLI display)
# ---------------------------------------------------------------------------


def _story_event_text(event: dict) -> str:
    """Render a native edit as a delta only when the shim proved the append."""
    if event.get("extends") and not isinstance(event.get("append_text"), str):
        return "[revised] " + _display_text(event.get("text", ""))
    text = _display_text(event.get("append_text", event.get("text", "")))
    return continuation_text(text) if event.get("extends") else text


def _transcript_menu_control_lines(event: dict, verbose: bool, colour: bool) -> list[str]:
    """A recorded menu's non-choice controls, as state/wait showed them.

    The event carries the same interactions and screen buttons a live
    game_state does; rebuilding the surface from them keeps every number
    equal to the one act used for that menu.
    """
    game_state = dict(event)
    if not isinstance(game_state.get("screen_buttons"), list):
        game_state["screen_buttons"] = [
            dict(label=row.get("display_label") or row.get("label") or "", id=row.get("id"),
                 index=row.get("index"), screen=row.get("screen", ""),
                 actions=list(row.get("action_names") or []), is_disabled=bool(row.get("disabled")),
                 **({"category": row["category"]} if row.get("category") else {}))
            for row in event.get("interactions") or []
            if isinstance(row, dict) and row.get("source") == "button"]
    data = build_state_data({"status": "waiting_for_input", "pending_request": event,
                             "game_state": game_state})
    surface = PresentedSurface(data)
    pending = surface.pending or {}
    lines: list[str] = []
    actions = [
        action for action in pending.get("actions") or []
        if (isinstance(action, dict) and str(action.get("label") or "").strip()
            and not _is_suppressed_pending_action(action)
            and (action.get("category") or not item_is_disabled(action)))
    ]
    bare = [a for a in actions if not a.get("category")]
    if bare:
        lines.append("")
        for action in bare:
            annotation = action.get("annotation", "")
            entry = "  " + act_call(action.get("label", "?")) + (f" — {annotation}" if annotation else "")
            lines.append(_dim(entry) if colour else entry)
    categorized = [a for a in actions if a.get("category")]
    if categorized:
        lines.extend(_format_pending_action_groups(categorized, pending.get("_button_categories")))
    if surface.buttons and "buttons" in surface.visible_sections(full=verbose):
        text = format_categorized_buttons(surface.buttons, surface.categories)
        if text:
            lines.append("")
            lines.append(text)
    return lines


def format_event(
    event: dict, colour: bool = True, quiet: bool = False, show_stats: bool = True,
    verbose: bool = True, visible_labels: Optional[Set[str]] = None,
) -> Optional[str]:
    """Convert a bridge event dict into a human-readable line or block."""
    # Flattening keeps one label per row; multi-line choice labels get their
    # own lines back from the raw text (see format_pending_text).
    raw_value = event.get("value")
    raw_choice_labels = {}
    for raw in (event.get("full_items") or []) + (event.get("choices") or []):
        label = raw.get("label") if isinstance(raw, dict) else raw
        if isinstance(label, str) and "\n" in label.strip():
            raw_choice_labels.setdefault(render_game_label(label), label)
    event = render_game_fields(event)
    etype = event.get("type", "")
    notice = _control_notice_text(event)
    if notice:
        return notice
    if etype == "command_result" and event.get("late_command_result"):
        return _late_command_result_text(event) if _late_command_result_shown(event) else None

    # In quiet mode, hide certain events (but keep user actions visible)
    if quiet:
        if etype == "request_resolved" and event.get("by") != "user":
            return None
        if etype == "command_result":
            return None

    if etype == "dialogue":
        char = render_speaker(event.get("character") or event.get("who") or "Narrator")
        text = _story_event_text(event)
        user = event.get("user_initiated")
        prefix = _yellow("[user] ") if user and colour else "[user] " if user else ""
        if colour:
            return f"{prefix}{_cyan('[' + char + ']')} {text}"
        return f"{prefix}[{char}] {text}"

    if etype == "delivery_gap":
        return _delivery_gap_text(event)

    if etype == "game_restarted":
        # A reader's notice, not story: the game was replaced mid-read.
        return _display_text(event.get("text", ""))

    if etype == "notification":
        return "[Notification] " + _display_text(event.get("text", ""))

    if etype == "narration":
        text = _story_event_text(event)
        if not text.strip():
            return None
        user = event.get("user_initiated")
        prefix = _yellow("[user] ") if user and colour else "[user] " if user else ""
        if colour:
            return f"{prefix}  {text}"
        return f"{prefix}  {text}"

    if etype == "screen_text":
        # Overlay / modal panel text (Roadwarden's journal, Echoes' KIT-LOG-MAP
        # panels). This is real story content. Most screen_content remains
        # stateful (passive overlay snapshots are the narrow exception), but
        # this explicit event had no branch here and fell through to the unknown-type
        # tail and was dropped whenever verbose was off.  handle_transcript()
        # is the only caller that passes verbose=False, which is exactly how a
        # transcript full of panel text reported "(empty transcript)".
        texts = [
            _display_text(str(t)).strip()
            for t in (event.get("texts") or [])
        ]
        texts = [t for t in texts if t]
        if not texts:
            return None
        return "\n".join("  " + t for t in texts)

    if etype == "choice_request":
        choices = event.get("choices", [])
        full_items = event.get("full_items", [])
        visible_choices = [
            c for c in choices
            if not _is_suppressed_pending_choice(c)
        ]
        visible_full_items = [
            item for item in full_items
            if not _is_suppressed_pending_choice(item)
        ]
        has_enabled_choices = bool(visible_choices)
        if not has_enabled_choices and visible_full_items:
            has_enabled_choices = any(
                item
                and not item.get("is_caption")
                and not item.get("is_disabled")
                for item in visible_full_items
            )

        if quiet:
            # Quiet mode: just show the choices without the header
            lines = []
        else:
            # No header for a menu with nothing selectable (see
            # format_pending_text): its caption and Unavailable list say it.
            header = "--- CHOICE REQUIRED ---" if has_enabled_choices else None
            lines = [_bold(header) if colour else header] if header else []

        # Ren'Py menu captions give context to the choices.
        captions = [i["label"] for i in visible_full_items if i and i.get("is_caption")]
        if captions:
            for cap in captions:
                rendered_caption = f"| {cap}"
                lines.append(
                    f"  {_dim(rendered_caption) if colour else rendered_caption}"
                )

        projected = _build_pending(dict(event, choices=visible_choices, full_items=visible_full_items)) or {}
        for row in projected.get("choices") or []:
            if row.get("index") is None:
                continue
            display_id, c_label = row["index"], row["label"]
            suffix = choice_line_suffix(row)
            raw_label = raw_choice_labels.get(c_label, c_label)
            if colour:
                rows = label_row_lines(f"  {display_id}: ", raw_label, _dim(suffix) if suffix else "")
                rows[0] = rows[0].replace(f"  {display_id}: ", f"  {_yellow(str(display_id))}: ", 1)
                lines.extend(rows)
            else:
                lines.extend(label_row_lines(f"  {display_id}: ", raw_label, suffix))

        # Disabled choices: show as hints for options that may become available.
        # When visible_labels is provided, only show disabled choices whose
        # label is actually rendered on screen (some games hide insensitive
        # items entirely rather than dimming them).
        disabled_items = []
        for i in visible_full_items:
            if not i or not i.get("is_disabled") or i.get("is_caption"):
                continue
            # The game's label as written: "Unavailable:" is our marker, and a
            # label's own "(disabled)" wording is game text.
            lbl = str(i["label"] or "").rstrip()
            if visible_labels is not None and lbl not in visible_labels:
                continue
            disabled_items.append(i)
        if disabled_items and not quiet:
            # Filter out empty/whitespace-only disabled labels.
            _vis_disabled = []
            for item in disabled_items:
                label = str(item["label"] or "").rstrip()
                if label.strip():
                    _vis_disabled.append(label + choice_line_suffix(item))
            if _vis_disabled:
                lines.append("")
                dis_hdr = "Unavailable:"
                lines.append(f"  {_dim(dis_hdr) if colour else dis_hdr}")
                for label in _vis_disabled:
                    lines.append(f"  {_dim('- ' + label) if colour else '- ' + label}")

        # Non-choice interactions (topics, nav, promoted, etc.).
        # Use canonical interactions when available, fall back to legacy.
        _cr_interactions = event.get("interactions")
        if isinstance(_cr_interactions, list):
            if not quiet:
                # The menu's other controls, numbered by the allocator state,
                # wait and act use: a past menu reads as it did live.
                lines.extend(_transcript_menu_control_lines(event, verbose, colour))
        else:
            # Legacy path: promoted_buttons + screen_buttons.
            promoted_buttons = event.get("promoted_buttons", [])
            if promoted_buttons and not quiet:
                visible_promoted = [
                    pb for pb in promoted_buttons
                    if not _is_suppressed_pending_action(pb)
                ]
                if visible_promoted:
                    lines.append("")
                for pb in visible_promoted:
                    pb_label = pb.get("label", "?")
                    pb_ann = pb.get("annotation", "")
                    entry = "  " + act_call(pb_label) + (f" \u2014 {pb_ann}" if pb_ann else "")
                    if colour:
                        lines.append(_dim(entry))
                    else:
                        lines.append(entry)

            screen_buttons = event.get("screen_buttons", [])
            if screen_buttons and not quiet:
                visible_sb = [
                    sb for sb in screen_buttons
                    if _categorize_button(sb) is not None
                ]
                if visible_sb:
                    lines.append("")
                    btn_text = format_screen_buttons(
                        visible_sb, colour=colour, quiet=False,
                        screen_categories=event.get("button_categories"),
                        verbose=verbose,
                    )
                    if btn_text:
                        lines.append(btn_text)

        if not quiet:
            message = "" if has_enabled_choices else _no_enabled_choices_guidance(
                category for category in (
                    _categorize_button(sb) for sb in event.get("screen_buttons") or []
                    if not sb.get("disabled"))
                if category is not None)
            if message:
                lines.append("")
                lines.append(_dim(message) if colour else message)
            lines.append("---")

        # Include inventory/stats context if present (suppressed when
        # show_stats is False to reduce noise in --wait output).
        if show_stats:
            inv = event.get("inventory", [])
            stats = dict(event.get("stats") or {})
            inv_label = stats.pop("_inventory_label", "Evidence") if stats else "Evidence"
            # Strip metadata keys before display.
            if stats:
                stats = {k: v for k, v in stats.items() if not k.startswith("_")}
            if inv:
                lines.append("")
                hdr = f"{inv_label}:"
                lines.append(_dim(hdr) if colour else hdr)
                for name in _inventory_display_names(inv, with_quantity=True):
                    lines.append(f"  \u2022 {name}")
            if stats:
                lines.append("")
                lines.append(_dim("Stats:") if colour else "Stats:")
                for k, v in stats.items():
                    if k.endswith("_desc"):
                        continue
                    desc = stats.get(f"{k}_desc")
                    # render_game_fields renders values; keys are game text too.
                    key = render_game_label(k)
                    if desc:
                        lines.append(f"  {key}: {v} ({desc})")
                    else:
                        lines.append(f"  {key}: {v}")
        if quiet:
            # In quiet mode: show choices with numbers but without header/separator
            result_lines = ["  {}: {}".format(row["index"], row["label"])
                            for row in projected.get("choices") or []
                            if row.get("index") is not None]
            return "\n".join(result_lines) if result_lines else None
        return "\n".join(lines)

    if etype == "input_request":
        prompt = _normalize_input_prompt(event.get("prompt", "Enter text:"))
        if event.get("prompt_unverified") is True:
            prompt = f"Prompt (unverified): {prompt}"
        if quiet:
            # Quiet mode: just show the prompt without the header
            return prompt
        if colour:
            return _bold(f"--- INPUT REQUIRED: {prompt} ---")
        return f"--- INPUT REQUIRED: {prompt} ---"

    if etype == "scene":
        if not verbose:
            return None
        name = event.get("name", "")
        if colour:
            return _dim(f"(scene: {name})")
        return f"(scene: {name})"

    if etype == "show":
        if not verbose:
            return None
        name = event.get("name", "")
        if colour:
            return _dim(f"(show: {name})")
        return f"(show: {name})"

    if etype == "hide":
        if not verbose:
            return None
        name = event.get("name", "")
        if colour:
            return _dim(f"(hide: {name})")
        return f"(hide: {name})"

    if etype == "text_overlay":
        text = event.get("text", "")
        if colour:
            return f"  {_bold(text)}"
        return f"  {text}"

    if etype == "pause":
        if quiet or not verbose:
            return None
        delay = event.get("delay")
        msg = f"(pause: {delay}s)" if delay is not None else "(pause)"
        return _dim(msg) if colour else msg

    if etype in ("nvl_show", "nvl_hide", "mod_loaded", "context"):
        # Hide these in quiet mode or non-verbose mode
        if quiet or not verbose:
            return None
        if colour:
            return _dim(f"[{etype}]")
        return f"[{etype}]"

    if etype == "nvl_clear":
        if not verbose:
            return None
        return _dim("---") if colour else "---"

    if etype == "game_started":
        # Hide in quiet mode or non-verbose
        if quiet or not verbose:
            return None
        name = event.get("name", "")
        if colour:
            return _green(f"\u25b6 Game started: {name}")
        return f"> Game started: {name}"

    if etype in LIFECYCLE_ROW_TYPES or etype == ENDING_ROW_TYPE:
        boundary = _timeline_boundary_text(event)
        if boundary:
            return _dim(boundary) if colour and etype == "game_resumed" else boundary
        if quiet or not verbose:
            return None
        line = "{} ({})".format(etype, event.get("reason", "")) if event.get("reason") else etype
        return _dim(line) if colour else line

    if etype == "request_resolved":
        by = event.get("by", "")
        if by == "user":
            value = event.get("value", "?")
            line = f"[user chose] {value}"
            return _yellow(line) if colour else line
        return None  # other resolutions are internal

    if etype in (
        "command_result", "observation_started", "observation_progress",
    ):
        return None  # internal, not shown to the player

    if etype == "user_choice":
        label = event.get("label", "?")
        line = f"[user chose] {label}"
        return _yellow(line) if colour else line

    if etype == "choice_resolved":
        # The agent's own pick: without it a re-read transcript shows
        # every past menu as unresolved. Human clicks and auto-advance render
        # through their own user_choice / auto_skipped rows.
        if event.get("resolved_by") == "other":
            # A timer, HUD control or game code ended the menu.
            line = "[menu ended without a pick]"
            return _yellow(line) if colour else line
        if event.get("resolved_by") not in ("shim", "external") or event.get("success") is False:
            return None
        line = f"[you chose] {event.get('label', '?')}"
        return _yellow(line) if colour else line

    if etype == "input_resolved":
        # The agent's own answer to an input prompt, beside choice_resolved:
        # without it a re-read transcript shows the prompt and not the reply.
        if event.get("resolved_by") not in ("shim", "external") or event.get("success") is False:
            return None
        if event.get("masked"):
            line = "[you entered a hidden value]"
        else:
            # Quote what was typed, whitespace included, as one escaped row;
            # only terminal instructions are removed.
            typed = "" if raw_value is None else str(raw_value)
            typed = "\t".join(terminal_text(part) for part in typed.split("\t"))
            line = "[you entered] {}".format(json.dumps(typed, ensure_ascii=False))
        return _yellow(line) if colour else line

    if etype == "auto_skipped":
        label = event.get("label", "?")
        text = event.get("text")
        line = f"[only option, taken automatically] {label}"
        if text:
            line += f"\n  {text}"
        for disabled in _auto_skipped_disabled_choices(event):
            line += f"\n  [unavailable] {disabled}"
        return _dim(line) if colour else line

    if etype == "inventory_update":
        if not verbose and event.get("changed") is None:
            return None
        # Use the same delta semantics as wait, including removal to empty.
        labels = build_wait_data([_without_late(event)]).get("status", {}).get("inventory", [])
        if not labels:
            return None
        line = "[inventory] " + ", ".join(labels)
        return _dim(line) if colour else line

    if etype == "stats_update":
        if not verbose:
            return None
        # Show only changed keys when available.
        changed = event.get("changed")
        stats = event.get("stats", {})
        if changed is not None and len(changed) < len(stats):
            # Incremental update -- show only what changed.
            # In non-verbose mode, skip metadata keys (prefixed with _).
            if verbose:
                parts = [f"{render_game_label(k)}: {v}" for k, v in changed.items()]
            else:
                parts = [f"{render_game_label(k)}: {v}" for k, v in changed.items()
                         if not k.startswith("_")]
            if not parts:
                return None
            line = "[stats] " + ", ".join(parts)
        elif stats:
            if not verbose:
                return None  # suppress full stats dump in non-verbose
            # Initial push or full reset -- just note the count.
            line = f"[stats] {len(stats)} stats tracked"
        else:
            return None
        return _dim(line) if colour else line

    if etype == "screen_content":
        texts = [_display_text(t) for t in event.get("texts", [])]
        buttons = event.get("buttons", [])
        screens = event.get("screens", [])
        user = event.get("user_initiated")
        if quiet and not texts and not buttons and not user:
            return None
        lines = []
        if user:
            parts = ["[user screen change]"]
            added = event.get("screens_added")
            removed = event.get("screens_removed")
            if added:
                parts.append("+" + ",".join(added))
            if removed:
                parts.append("-" + ",".join(removed))
            hint = " ".join(parts)
            lines.append(_yellow(hint) if colour else hint)
        screen_label = ", ".join(screens) if screens else "unknown"
        if not quiet and verbose:
            header = f"[screen: {screen_label}]"
            lines.append(_dim(header) if colour else header)
        _modal_set = set(event.get("modal_screens") or [])
        _text_sources = event.get("text_sources", [])
        if _modal_set and _text_sources and len(_text_sources) == len(texts):
            _base = [t for t, s in zip(texts, _text_sources) if s not in _modal_set]
            _modal: Dict[str, List[str]] = {}
            for t, s in zip(texts, _text_sources):
                if s in _modal_set:
                    _modal.setdefault(s, []).append(t)
            _screen_names = event.get("screen_names", {})
            for t in _base:
                lines.append(f"  {t}")
            for _ms, _mt in _modal.items():
                _ms_label = _screen_names.get(_ms, _ms)
                hdr = f"[{_ms_label}]"
                lines.append(_bold(hdr) if colour else hdr)
                for t in _mt:
                    lines.append(f"  {t}")
        else:
            for t in texts:
                lines.append(f"  {t}")
        interactions = event.get("interactions")
        if interactions:
            itr_text = format_interactions(
                interactions, colour=colour, quiet=quiet,
                verbose=verbose,
                extra_categories=event.get("button_categories"),
            )
            if itr_text:
                lines.append(itr_text)
        elif buttons:
            btn_text = format_screen_buttons(
                buttons, screens, colour=colour, quiet=quiet,
                screen_categories=event.get("button_categories"),
                verbose=verbose,
            )
            if btn_text:
                lines.append(btn_text)
        return "\n".join(lines) if lines else None

    if etype == "screenshot":
        return None

    # Unknown event type -- show raw for debugging in verbose mode only.
    if not verbose:
        return None
    return (
        _dim(f"[{etype}] {json.dumps(event, ensure_ascii=False)[:120]}")
        if colour
        else f"[{etype}] {json.dumps(event, ensure_ascii=False)[:120]}"
    )


# Each of these is its own happening: two equal ones are two events. Every
# other row (screens, overlays, stats, scenes) is state a republish repeats.
_HAPPENING_EVENT_TYPES = frozenset({"dialogue", "narration", "notification", "user_choice", "request_resolved"})


def format_events(
    events: List[dict], colour: bool = True, quiet: bool = False,
    show_stats: bool = True, verbose: bool = True,
) -> str:
    """Format a list of events into a multi-line string."""
    lines: list[str] = []
    prev: Optional[str] = None
    for ev in events:
        formatted = format_event(ev, colour=colour, quiet=quiet,
                                 show_stats=show_stats, verbose=verbose)
        # A republished stateful row reads the same twice; two equal
        # notifications or picks are two events.
        if formatted is not None and (formatted != prev or ev.get("type") in _HAPPENING_EVENT_TYPES):
            lines.append(formatted)
            prev = formatted
    return "\n".join(lines)


def format_pending_request(
    pending: dict, colour: bool = True, quiet: bool = False, show_stats: bool = True,
    verbose: bool = True, visible_labels: Optional[Set[str]] = None,
) -> str:
    """Format a pending request for display (choice or input)."""
    return format_event(pending, colour=colour, quiet=quiet, show_stats=show_stats,
                        verbose=verbose, visible_labels=visible_labels) or ""


# ---------------------------------------------------------------------------
# Button classification
# ---------------------------------------------------------------------------

def _is_disabled_button(actions: List[str]) -> bool:
    """Return True if the button's actions indicate it is disabled / no-op."""
    return actions_are_disabled(actions)


def _button_is_disabled(btn: dict) -> bool:
    return item_is_disabled(btn)


# No screen-name table: a name match here would reclassify or hide every
# game's live buttons. Game screens belong in their adapter (the Roadwarden
# adapter categorizes its own).

# Default category metadata: (header, hint, compact). The hint names the
# call shape (see category_hint), rendered in the reader's interface.
# compact=True renders labels pipe-separated on one line.
# Game-specific categories are registered via the shim's
# _vnf_register_button_category() and arrive in screen_content
# events as button_categories.  Use get_category_meta() to merge.
_CATEGORY_META: Dict[str, tuple] = {
    # One name for a story decision, whether the game draws it as a menu or
    # as screen buttons ("CHOICES" beside "CHOICE REQUIRED" read as two
    # kinds of thing).
    "choices":    ("CHOICE REQUIRED", "act_number", False),
    "items":      ("ITEMS",          "act_number", False),
    "raw_item_actions": ("UNLABELED ITEM ACTIONS", "act_raw", False),
    "rest_util":  ("OPTIONS",        "act_label", False),
    "navigation": ("NAVIGATION",     "act_label", True),
    "info":       ("INFO",           None,        False),
    # Not "OTHER BUTTONS": an unparsed row can land here too, so the header
    # claims nothing about clickability.
    "other":      ("OTHER",          "act_label", False),
    "keys":       ("KEY BINDINGS",   "act_number", False),
    "adjustments": ("SLIDERS",       "adjust", False),
    "drags":      ("DRAGS",          "drag", False),
}


def act_call(target) -> str:
    """The act call for one control, in the reader's syntax.

    MCP reads ``act(target="Talk")``, the CLI ``act "Talk"``.
    """
    return tool_ref("act", target=target, phrase=False).strip("`")


def category_hint(hint: str | None) -> str | None:
    """The "Use:" line of a category, in the syntax of the reader's interface.

    One rule for every renderer: MCP reads ``drag(source=<SOURCE>,
    target=<TARGET>)``, the CLI ``drag <SOURCE> --to <TARGET>``.
    """
    def call(name, *args, **kwargs):
        return tool_ref(name, *args, phrase=False, **kwargs).strip("`")
    number, label = act_call(Slot("<N>")), act_call("<label>")
    calls = {
        "act_number": "{} or {}".format(number, label),
        "act_raw": "{} or {}".format(number, act_call("<raw id>")),
        "act_label": label,
        "adjust": call("adjust", target=Slot("<N>"), value=Slot("<position>")),
        "drag": call("drag", source=Slot("<SOURCE>"), target=Slot("<TARGET>")),
    }
    return "Use: " + calls[hint] if hint else None


# Default display order.  Game-specific categories are inserted
# before "navigation" when discovered.
_CATEGORY_ORDER = [
    "choices", "items", "raw_item_actions",
    "rest_util", "navigation", "other", "info", "keys", "adjustments", "drags",
]


def get_category_meta(
    extra: dict[str, dict] | None = None,
) -> tuple[dict[str, tuple], list[str]]:
    """Merge default and game-registered category metadata.

    Args:
        extra: button_categories dict from screen_content event.
               Each value: {"header": str, "compact": bool}.

    Returns:
        (meta_dict, order_list) — merged metadata and display order.
    """
    if not extra:
        return _CATEGORY_META, _CATEGORY_ORDER

    meta = dict(_CATEGORY_META)
    order = list(_CATEGORY_ORDER)
    # Insert game categories before "navigation".
    insert_idx = order.index("navigation") if "navigation" in order else len(order)
    for name, info in extra.items():
        if name not in meta:
            header = info.get("header", name.upper())
            compact = info.get("compact", False)
            meta[name] = (header, None, compact)
            order.insert(insert_idx, name)
            insert_idx += 1
    return meta, order

# Map interaction types (from shim) to display categories.
_INTERACTION_TYPE_TO_CATEGORY: Dict[str, str] = {
    "choice": "choices",
    "items":  "items",
    "topic":  "topics",
    "nav":    "navigation",
    "shop":   "shop",
    "info":   "info",
    "other":  "other",
    "key":    "keys",
    "bar":    "adjustments",
    "drag":   "drags",
}


def _categorize_button(btn: dict, screen_categories: Optional[dict] = None) -> Optional[str]:
    """Assign a display category to a button.

    Returns None to hide the button from display entirely.
    """
    if item_is_default_focus_chrome(btn):
        return None
    screen = btn.get("screen", "")
    actions = btn.get("actions", [])

    # Game-specific overrides first.
    cats = screen_categories or {}
    if screen in cats:
        return cats[screen]

    # Action-based heuristics.
    action_set = set(actions)

    if "ChoiceReturn" in action_set:
        return "choices"
    if "Return" in action_set:
        return "navigation"
    if "shopscreen" in screen:
        return "shop"
    if action_set & {
        "ShowMenu", "QuickSave", "QuickLoad", "Save", "Load",
        "LoadMostRecent", "Quit", "OpenURL",
    }:
        return "navigation"
    # Quick-menu file actions ("Q.Load" = FileLoad) are navigation chrome;
    # the same actions on the save/load screens are the slot buttons.
    if action_set & _QUICK_FILE_ACTIONS and screen not in _FILE_SLOT_SCREENS:
        return "navigation"
    if screen == "menu":
        return "navigation"
    if screen == "quick_menu":
        return "navigation"
    if "Jump" in action_set and screen == "nvl":
        return "topics"

    # NullAction = informational.
    if _is_disabled_button(actions):
        return "info"

    return "other"


# ---------------------------------------------------------------------------
# Button and interaction formatting
# ---------------------------------------------------------------------------

def format_screen_buttons(
    buttons: List[dict],
    screens: Optional[List[str]] = None,
    colour: bool = True,
    quiet: bool = False,
    screen_categories: Optional[dict] = None,
    verbose: bool = True,
) -> str:
    """Format screen buttons grouped by category.

    Button indices match the original flat list so ``act <N>`` resolves
    correctly on the shim side.  In quiet mode only actionable
    categories (choices, topics, shop, other) are shown.
    """
    buttons = render_game_fields(buttons)
    if not buttons:
        return ""

    # --- Bucket buttons by category, preserving original 1-based index ---
    buckets: Dict[str, List[Tuple[int, dict]]] = {}
    for flat_idx, b in enumerate(buttons, 1):
        cat = _button_category_value(b) or _categorize_button(b, screen_categories)
        if cat is None:
            continue
        buckets.setdefault(cat, []).append((flat_idx, b))

    if not buckets:
        return ""

    lines: list = []

    meta, order = get_category_meta(screen_categories)
    order = list(order)
    for cat in buckets:
        if cat not in order:
            insert_idx = order.index("navigation") if "navigation" in order else len(order)
            order.insert(insert_idx, cat)

    for cat in order:
        cat_entries = buckets.get(cat)
        if not cat_entries:
            continue
        header_text, hint, compact = meta.get(
            cat, (cat.upper(), "act_label", False))

        if quiet:
            # Quiet mode: only show actionable categories.
            if cat in ("info",):
                continue
            for flat_idx, b in cat_entries:
                label = _button_display_label(b) or "?"
                disabled = _button_is_disabled(b)
                suffix = (
                    ""
                    if not disabled or label.rstrip().endswith("(disabled)")
                    else f"  {_dim('(disabled)') if colour else '(disabled)'}"
                )
                if colour:
                    lines.append(f"  {_yellow(str(flat_idx))}: {label}{suffix}")
                else:
                    lines.append(f"  {flat_idx}: {label}{suffix}")
            continue

        # Verbose mode -- show header and buttons.
        hdr = f"--- {render_game_label(header_text)} ---"
        lines.append(_bold(hdr) if colour else hdr)

        if compact:
            # Render as pipe-separated labels on one line.
            # Append "(disabled)" to grayed-out buttons so agents reading
            # plain text can distinguish clickable from not.  Colour
            # mode also dims the label for extra contrast.
            parts = []
            for _, b in cat_entries:
                lbl = _button_display_label(b) or "?"
                disabled = _button_is_disabled(b)
                if disabled:
                    marked = _mark_disabled(lbl)
                    parts.append(_dim(marked) if colour else marked)
                else:
                    parts.append(lbl)
            line = "  " + "  |  ".join(parts)
            lines.append(line)
        else:
            for flat_idx, b in cat_entries:
                label = _button_display_label(b) or "?"
                actions = b.get("actions", [])
                screen = b.get("screen", "")

                if cat == "info":
                    # Info items: text under the caption marker, no number.
                    lines.append(f"  {_dim('| ' + label) if colour else '| ' + label}")
                elif verbose:
                    action_str = ", ".join(actions)
                    screen_hint = f"  [{screen}]" if screen else ""
                    if colour:
                        lines.append(
                            f"  {_yellow(str(flat_idx))}: {label}  "
                            f"{_dim('(' + action_str + ')' + screen_hint)}"
                        )
                    else:
                        lines.append(
                            f"  {flat_idx}: {label}  ({action_str}){screen_hint}"
                        )
                else:
                    if colour:
                        lines.append(f"  {_yellow(str(flat_idx))}: {label}")
                    else:
                        lines.append(f"  {flat_idx}: {label}")

        if hint:
            hint = category_hint(hint)
            lines.append(_dim(hint) if colour else hint)

    return "\n".join(lines)


def _interaction_category(itr: dict) -> str:
    itype = itr.get("type", "other")
    cat = itr.get("category")
    if not cat:
        action_cat = _categorize_button({
            "screen": itr.get("screen", ""),
            "actions": itr.get("action_names", []),
        })
        if itr.get("source") == "button" and action_cat:
            cat = action_cat
    if not cat and itype != "other":
        cat = _INTERACTION_TYPE_TO_CATEGORY.get(itype)
    if not cat:
        cat = _categorize_button({
            "screen": itr.get("screen", ""),
            "actions": itr.get("action_names", []),
        }) or _INTERACTION_TYPE_TO_CATEGORY.get(itype, "other")
    return cat


def _categorize_interactions(interactions: list[dict]) -> dict[str, list[dict]]:
    buckets: Dict[str, List[dict]] = {}
    for itr in interactions:
        if item_is_default_focus_chrome(itr):
            continue
        buckets.setdefault(_interaction_category(itr), []).append(itr)
    return buckets


def _with_interaction_display_indices(
    interactions: list[dict],
    extra_categories: dict[str, dict] | None = None,
) -> dict[str, list[dict]]:
    buckets = _categorize_interactions(interactions)
    clean = {category: [{key: value for key, value in item.items()
                         if key != "display_index"} for item in entries]
             for category, entries in buckets.items()}
    return _with_display_indices(clean, extra_categories)


def _apply_display_index_offset(
    buckets: dict[str, list[dict]],
    offset: int,
) -> dict[str, list[dict]]:
    if offset <= 0:
        return buckets
    adjusted: dict[str, list[dict]] = {}
    for cat, entries in buckets.items():
        adjusted_entries = []
        for itr in entries:
            entry = dict(itr)
            if entry.get("display_index") is not None:
                entry["display_index"] = entry["display_index"] + offset
            adjusted_entries.append(entry)
        adjusted[cat] = adjusted_entries
    return adjusted


def format_interactions(
    interactions: List[dict],
    colour: bool = True,
    quiet: bool = False,
    verbose: bool = False,
    show_choices: bool = True,
    display_index_offset: int = 0,
    extra_categories: dict[str, dict] | None = None,
) -> str:
    """Format a canonical interaction list grouped by type.

    When show_choices is False, choice-type interactions are skipped
    (they're rendered separately by format_event for choice_request).
    """
    interactions = render_game_fields(interactions)
    if not interactions:
        return ""

    # Bucket by display category and assign contiguous visible indices.
    buckets = _with_interaction_display_indices(
        interactions, extra_categories=extra_categories)
    if not show_choices:
        buckets.pop("choices", None)
        buckets = _apply_display_index_offset(buckets, display_index_offset)

    if not buckets:
        return ""

    lines: list = []

    order = _ordered_categories(buckets.keys(), extra_categories)

    for cat in order:
        cat_entries = buckets.get(cat)
        if not cat_entries:
            continue
        meta, _base_order = get_category_meta(extra_categories)
        header_text, hint, compact = meta.get(
            cat, (cat.upper(), "act_label", False))

        if quiet:
            if cat in ("info",):
                continue
            for itr in cat_entries:
                label = itr.get("display_label", "?")
                disabled = item_is_disabled(itr)
                suffix = (
                    ""
                    if not disabled or label.rstrip().endswith("(disabled)")
                    else f"  {_dim('(disabled)') if colour else '(disabled)'}"
                )
                idx = itr.get("display_index", "?")
                marker = f"{idx}:" if idx is not None else ("|" if itr.get("caption") else "-")
                if colour:
                    lines.append(f"  {_yellow(marker)} {label}{suffix}")
                else:
                    lines.append(f"  {marker} {label}{suffix}")
            continue

        hdr = f"--- {render_game_label(header_text)} ---"
        lines.append(_bold(hdr) if colour else hdr)

        if compact:
            parts = []
            for itr in cat_entries:
                lbl = itr.get("display_label", "?")
                disabled = item_is_disabled(itr)
                if disabled:
                    marked = _mark_disabled(lbl)
                    parts.append(_dim(marked) if colour else marked)
                else:
                    parts.append(lbl)
            line = "  " + "  |  ".join(parts)
            lines.append(_dim(line) if colour else line)
        else:
            # Group items by subcategory when available.
            _has_subcats = (cat == "items"
                           and any(e.get("category") for e in cat_entries))
            if _has_subcats:
                # Bucket by subcategory, preserving order of first appearance.
                _sub_order: list = []
                _sub_buckets: Dict[str, list] = {}
                _no_cat: list = []
                for itr in cat_entries:
                    sc = itr.get("category", "")
                    if sc:
                        if sc not in _sub_buckets:
                            _sub_order.append(sc)
                            _sub_buckets[sc] = []
                        _sub_buckets[sc].append(itr)
                    else:
                        _no_cat.append(itr)
                _all_groups = [(sc, _sub_buckets[sc]) for sc in _sub_order]
                if _no_cat:
                    _all_groups.append(("Other", _no_cat))
                for _sc_name, _sc_items in _all_groups:
                    sc_hdr = f"  {render_game_label(_sc_name)}:"
                    lines.append(_bold(sc_hdr) if colour else sc_hdr)
                    for itr in _sc_items:
                        label = itr.get("display_label", "?")
                        idx = itr.get("display_index", "?")
                        marker = f"{idx}:" if idx is not None else ("|" if itr.get("caption") else "-")
                        ann = itr.get("annotation", "")
                        ann_suffix = f" \u2014 {ann}" if ann else ""
                        if colour:
                            lines.append(f"    {_yellow(marker)} {label}{_dim(ann_suffix) if ann_suffix else ''}")
                        else:
                            lines.append(f"    {marker} {label}{ann_suffix}")
            else:
                for itr in cat_entries:
                    label = itr.get("display_label", "?")
                    disabled = item_is_disabled(itr)
                    idx = itr.get("display_index", "?")
                    marker = f"{idx}:" if idx is not None else ("|" if itr.get("caption") else "-")
                    ann = itr.get("annotation", "")

                    if cat == "info":
                        lines.append(f"  {_dim('| ' + label) if colour else '| ' + label}")
                    elif verbose:
                        action_strs = itr.get("action_strs", [])
                        action_str = ", ".join(action_strs)
                        screen = itr.get("screen", "")
                        screen_hint = f"  [{screen}]" if screen else ""
                        if colour:
                            lines.append(
                                f"  {_yellow(marker)} {label}  "
                                f"{_dim('(' + action_str + ')' + screen_hint)}"
                            )
                        else:
                            lines.append(
                                f"  {marker} {label}  ({action_str}){screen_hint}"
                            )
                    else:
                        ann_suffix = f" \u2014 {ann}" if ann else ""
                        if disabled:
                            entry = f"  {_dim('- ' + label + ann_suffix) if colour else '- ' + label + ann_suffix}"
                            lines.append(entry)
                        elif colour:
                            lines.append(f"  {_yellow(marker)} {label}{_dim(ann_suffix) if ann_suffix else ''}")
                        else:
                            lines.append(f"  {marker} {label}{ann_suffix}")

        if hint:
            hint = category_hint(hint)
            lines.append(_dim(hint) if colour else hint)

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Session-dependent screen/interaction helpers
# ---------------------------------------------------------------------------

def _get_live_screen(session: Any) -> Optional[dict]:
    """Return the bridge's current /screen snapshot when available.

    Transcript screen_content can lag behind modal/screen transforms. The
    state command already prefers /screen; action rendering needs the same source
    when resolving overlay buttons.
    """
    getter = getattr(session, "_get", None)
    if not callable(getter):
        return None
    try:
        code, data = getter("/screen", timeout=2.0)
    except Exception:
        return None
    if code == 200 and data:
        screen = data.get("screen")
        if screen and not screen.get("_lightweight") and (
            "buttons" in screen
            or "interactions" in screen
            or isinstance(screen.get("screens"), list)
        ):
            return screen
    return None


def _get_latest_screen_buttons(session: Any) -> Optional[dict]:
    """Return the latest full screen snapshot, including a buttonless screen.

    A closed modal must not reappear just because it was the last screen with
    buttons. Lightweight say-progress events do not replace a full snapshot.
    ``session`` must support ``get_transcript(last_n=N)`` (duck-typed).
    """
    live_screen = _get_live_screen(session)
    if live_screen:
        return live_screen

    transcript = session.get_transcript(last_n=30)
    if transcript is None:
        return None
    for ev in reversed(transcript):
        if (ev.get("type") == "screen_content" and not ev.get("_lightweight")
                and ("buttons" in ev or "interactions" in ev
                     or isinstance(ev.get("screens"), list))):
            return ev
    return None


def _has_choice_overlay(sc_ev: Optional[dict], pending: Optional[dict]) -> bool:
    """Return True when a pending choice exists but the choice buttons
    aren't currently visible on screen (an overlay covers them)."""
    if not pending or pending.get("type") != "choice_request":
        return False
    if not sc_ev:
        return False
    if not sc_ev.get("overlay_active") and not sc_ev.get("modal_screens"):
        sc_screens = set(sc_ev.get("screens") or [])
        sc_screens.discard("vnf_command_poller")
        sc_screens.discard("vnf_player_debug")
        sc_screens.discard("llm_command_poller")
        sc_screens.discard("llm_player_debug")
        if not (sc_screens and sc_screens <= {"menu"}):
            return False
    sc_buttons = sc_ev.get("buttons", [])
    # Choice buttons have a ChoiceReturn action.
    if any("ChoiceReturn" in str(b.get("action_strs", ""))
           for b in sc_buttons):
        return False
    return True


def _get_latest_interactions(
    session: Any,
    pending: Optional[dict] = None,
    overlay_active: bool = False,
    ignore_screen: bool = False,
) -> list:
    """Get the current canonical interaction list.

    When overlay_active is True and pending has choices, the choices are
    marked disabled and the current screen_content buttons are used
    instead of the stale button set from menu creation time.

    ``session`` must support ``get_transcript(last_n=N)`` (duck-typed).
    """
    # Find the most recent screen_content interactions.
    live_screen = None
    sc_interactions = None
    if not ignore_screen:
        live_screen = _get_latest_screen_buttons(session)
        if live_screen and "interactions" in live_screen:
            sc_interactions = _normalize_interaction_disabled(
                live_screen.get("interactions") or []
            )

    pending_interactions = None
    if pending and "interactions" in pending:
        pending_interactions = _normalize_interaction_disabled(
            pending.get("interactions") or [])

    if pending_interactions is None:
        return sc_interactions if sc_interactions is not None else []

    if sc_interactions == []:
        return []

    if sc_interactions is not None and live_screen and live_screen.get("overlay_active"):
        return sc_interactions

    if sc_interactions is not None and _live_choices_differ(
        sc_interactions,
        pending_interactions,
    ):
        return sc_interactions

    if not overlay_active or sc_interactions is None:
        if sc_interactions is not None:
            return _merge_pending_choices_with_live_buttons(
                pending_interactions,
                sc_interactions,
            )
        return pending_interactions

    # Overlay covers the choices -- drop them entirely and use the
    # overlay's buttons.
    merged = _reclassify_nav_items(sc_interactions, skip_choices=True)
    return merged


def _merge_pending_choices_with_live_buttons(
    pending_interactions: list,
    live_interactions: list,
) -> list:
    """Keep pending choices, but refresh non-choice buttons from /screen.

    Choice requests can outlive quick-menu/nav updates in Roadwarden. The
    pending request is still the source of truth for hidden or subset choices,
    but live /screen interactions are more reliable for buttons such as
    Sleep/Travel.
    """
    live_non_choices = [
        i for i in live_interactions
        if i.get("type") != "choice"
    ]
    if not live_non_choices:
        return pending_interactions

    pending_choices = [
        i for i in pending_interactions
        if i.get("type") == "choice"
    ]
    if not pending_choices:
        return live_interactions

    return pending_choices + live_non_choices


def _choice_source_items(raw: dict) -> list:
    """Return the selectable source rows used to render a choice request."""
    full_items = raw.get("full_items")
    if isinstance(full_items, list) and full_items:
        return full_items
    choices = raw.get("choices")
    if isinstance(choices, list):
        return choices
    return []


def _choice_item_label(item: Any) -> str:
    if isinstance(item, dict):
        return _display_text(item.get("label", ""))
    return _display_text(item)


def _choice_equivalence_key(item: Any) -> tuple[str, bool, bool]:
    """Return a display-equivalence key for comparing choice rows.

    The bridge pending request is the source consumed by wait().  State may
    also include live/screen-derived choices, and those can echo the same rows
    with lightweight list-marker chrome stripped.  Compare on the stable user
    text while keeping disabled/caption rows distinct.
    """
    if isinstance(item, dict):
        disabled = item_is_disabled(item)
        caption = bool(item.get("is_caption"))
    else:
        disabled = False
        caption = False
    label = _choice_item_label(item).strip()
    label = label.lstrip("\u2022\u2023\u25e6\u2043").strip()
    return (label, disabled, caption)


def _live_choices_duplicate_pending(
    pending: dict,
    game_state: dict,
) -> bool:
    """Return True when live choices are only a duplicate-expanded pending.

    In that case state should format the same pending request as wait(), not
    renumber the duplicate live rows as additional choices.
    """
    pending_items = _choice_source_items(pending)
    live_items = _choice_source_items(game_state)
    if not pending_items or len(live_items) <= len(pending_items):
        return False

    pending_keys = [_choice_equivalence_key(item) for item in pending_items]
    live_keys = [_choice_equivalence_key(item) for item in live_items]
    if live_keys[:len(pending_keys)] != pending_keys:
        return False
    pending_key_set = set(pending_keys)
    return all(key in pending_key_set for key in live_keys[len(pending_keys):])


def _normalize_interaction_disabled(interactions: list) -> list:
    normalized = []
    for itr in interactions:
        if not isinstance(itr, dict):
            normalized.append(itr)
            continue
        updated = dict(itr)
        if _button_is_disabled(updated):
            updated["disabled"] = True
        normalized.append(updated)
    return normalized


def _interaction_lookup(interactions: list) -> dict[tuple[str, str], dict]:
    lookup = {}
    ambiguous = set()
    for itr in _normalize_interaction_disabled(interactions):
        if not isinstance(itr, dict):
            continue
        label = _button_display_label(itr)
        if not label:
            continue
        key = (itr.get("screen", ""), label)
        if key in lookup:
            ambiguous.add(key)
        else:
            lookup[key] = itr
    for key in ambiguous:
        lookup.pop(key, None)
    return lookup


def _live_choices_differ(
    live_interactions: list,
    pending_interactions: list,
) -> bool:
    """Return True when the current screen has a newer choice set.

    Ren'Py screens can recompute sensitivity/labels after a modal action
    without issuing a fresh choice_request. In that case the pending request is
    stale, but /screen already contains the actual actionable choices.
    """
    live_choices = [
        i for i in live_interactions
        if i.get("type") == "choice"
    ]
    pending_choices = [
        i for i in pending_interactions
        if i.get("type") == "choice"
    ]
    if not live_choices or not pending_choices:
        return False
    if len(live_choices) < len(pending_choices):
        return False

    def _signature(items: list) -> list[tuple[str, bool]]:
        return [
            (
                str(i.get("display_label") or "").strip(),
                bool(i.get("disabled")),
            )
            for i in items
        ]

    return _signature(live_choices) != _signature(pending_choices)


_QUICK_FILE_ACTIONS = {"FileLoad", "FileSave", "FileTakeScreenshot"}
_FILE_SLOT_SCREENS = {"save", "load", "file_slots"}

# System nav actions that should stay as "nav" (compact display).
_SYS_NAV_ACTIONS = {
    "ShowMenu", "QuickSave", "QuickLoad", "Save", "Load",
    "LoadMostRecent", "Quit", "MainMenu", "OpenURL",
}


def _reclassify_nav_items(
    interactions: list,
    skip_choices: bool = False,
) -> list:
    """Reclassify non-system nav buttons as 'items' and re-index.

    Content buttons (inventory items, shop items, etc.) are categorized
    as 'nav' by the shim because they're on menu/quick_menu screens.
    This function splits them into 'items' type so they render as
    indexed entries instead of compact pipe-separated navigation.
    """
    result = []
    idx = 1
    for itr in interactions:
        if skip_choices and itr.get("source") == "choice":
            continue
        itr_copy = dict(itr)
        if itr_copy.get("type") == "nav":
            action_set = set(itr_copy.get("action_names", []))
            if not (action_set & _SYS_NAV_ACTIONS):
                itr_copy["type"] = "items"
        if not itr_copy.get("disabled"):
            itr_copy["index"] = idx
            idx += 1
        result.append(itr_copy)
    return result


# ---------------------------------------------------------------------------
# Interaction matching
# ---------------------------------------------------------------------------

class InteractionMatch:
    """Outcome of resolving a label target against the interaction list.

    ``matched`` names the single control to act on.  ``ambiguous`` lists
    every candidate a tied exact match or a fuzzy hit found when the target
    did not resolve to exactly one — the caller fails closed and shows the
    list rather than guessing.  Neither is set when the target reached
    nothing at all. ``exact`` distinguishes an id/label/alias match from a
    prefix or substring that must retain its presented-decision binding.
    """

    __slots__ = ("matched", "ambiguous", "exact")

    def __init__(
        self,
        matched: Optional[dict] = None,
        ambiguous: Optional[list] = None,
        *,
        exact: bool = False,
    ) -> None:
        self.matched = matched
        self.ambiguous = ambiguous
        self.exact = exact

    def __bool__(self) -> bool:
        return self.matched is not None


def _resolve_label_interaction(
    target: str,
    interactions: list,
    hidden_choice_labels: Optional[Set[str]] = None,
) -> "InteractionMatch":
    """Resolve visible labels with the package/shim's single matching policy."""
    hidden = hidden_choice_labels or set()
    pool = [row for row in interactions if not (
        row.get("source") == "choice"
        and _normalize_label(str(row.get("display_label") or "")) in hidden)]
    matched, ambiguous, exact = match_control_label(target, pool)
    if not exact:
        # The displayed line (label plus its description, F-1) is a name of
        # its row, matched exactly and only when no label, id or alias did:
        # a row whose own label reads like another row's line keeps it.
        found = displayed_line_matches(target, pool)
        if found:
            return (InteractionMatch(matched=found[0], exact=True) if len(found) == 1
                    else InteractionMatch(ambiguous=found, exact=True))
    return InteractionMatch(matched=matched, ambiguous=ambiguous, exact=exact)


def displayed_line_matches(target: str, rows: list) -> list:
    """Rows whose displayed line (control_display_lines) is exactly ``target``."""
    from .target_matching import control_label_is_prompt, control_label_key
    literal, exact = control_label_key(target), control_label_key(target, exact=True)
    return [row for row in rows if not control_label_is_prompt(row) and any(
        control_label_key(line) == literal or control_label_key(line, exact=True) == exact
        for line in control_display_lines(row))]



# ---------------------------------------------------------------------------
# Choice matching helpers
# ---------------------------------------------------------------------------

def _shown_label_key(label) -> str:
    """Pairs a shown choice with its row: punctuation stays, so "Go!" and
    "Go?" keep their own annotations and lines."""
    from .target_matching import control_label_key
    return control_label_key(label).lower()


def shown_choice_aliases(choices: list) -> dict:
    """Names the agent read for annotated choices, keyed by label.

    Text prints an annotated choice as ``Label  (note)``; a pending choice
    may carry that note when its live row does not. Only displayed text is
    returned: an internal id is never a name here, so it matches exactly
    (through the row's own id) and never partially.
    """
    from .target_matching import control_label_text
    aliases: dict = {}
    for choice in choices or []:
        if not isinstance(choice, dict):
            continue
        label = control_label_text(choice.get("label") or choice.get("caption") or "")
        note = control_label_text(choice.get("annotation") or "")
        if not label.strip() or not note.strip():
            continue
        names = aliases.setdefault(_shown_label_key(label), [])
        for name in (label + u"  (" + note + u")", label + u" (" + note + u")",
                     note + u": " + label, note):
            if name not in names:
                names.append(name)
    return aliases


def _printed_choice_lines(printed: list) -> dict:
    """The numbered lines a reply printed for its choices, by label, in order:
    "2: Go right" and "2: Go right  (note)" as the reply showed them."""
    from .target_matching import control_label_text
    lines: dict = {}
    for choice in printed or []:
        if not isinstance(choice, dict) or choice.get("caption") or choice.get("disabled"):
            continue
        number = choice.get("index")
        label = control_label_text(choice.get("label") or "")
        if type(number) is not int or not label.strip():
            continue
        # The bare line, and the whole line as printed with its decoration.
        shown = [label] + ([label + choice_line_suffix(choice)] if choice_line_suffix(choice) else [])
        lines.setdefault(_shown_label_key(label), []).append(
            [u"%d%s %s" % (number, mark, text) for text in shown for mark in (":", ".")])
    return lines


def resolve_with_shown_choices(resolve, target: str, interactions: list, choices: list,
                               hidden_choice_labels: Optional[Set[str]] = None,
                               printed: Optional[list] = None) -> "InteractionMatch":
    """Resolve ``target`` once, with each row also answering to the annotated
    forms its choice was printed in. Matched rows are the caller's own.

    A row with its own annotation was printed with that one (the matcher
    already knows it), so a same-label sibling's note never names it.
    ``printed`` holds the reply's numbered choice rows: "2: Go right" and
    "2. Go right" name the choice row printed there, whole only (like an
    id). Same-label rows pair with their lines in order; when the counts
    differ every such row takes every line, so the line ties and refuses.
    """
    names = shown_choice_aliases(choices)
    lines = _printed_choice_lines(printed)
    key = lambda row: _shown_label_key(row.get("display_label") or row.get("label") or "")
    is_choice = lambda row: row.get("source") == "choice" or (
        row.get("type") == "choice" and row.get("source") not in ("button", "screen"))
    numbered = {}
    for label_key, label_lines in lines.items():
        rows = [row for row in interactions or [] if is_choice(row) and key(row) == label_key]
        if len(rows) == len(label_lines):
            numbered.update((id(row), forms) for row, forms in zip(rows, label_lines))
        else:
            every = [form for forms in label_lines for form in forms]
            numbered.update((id(row), every) for row in rows)
    originals, pool = {}, []
    for row in interactions or []:
        extra = names.get(key(row)) if names and not row.get("annotation") else None
        if row.get("screen") == "_focus_list" and _interaction_is_story_choice_candidate(row):
            # A decorated and a plain button can print the same label. Rank
            # their displayed names equally, keeping native ids for dispatch.
            visible = _button_display_label(row)
            if visible and visible != row.get("display_label"):
                extra = [visible] + (extra or [])
        whole = numbered.get(id(row))
        if extra or whole:
            copy = dict(row)
            if extra:
                copy["aliases"] = list(row.get("aliases") or ()) + extra
            if whole:
                copy["exact_aliases"] = list(row.get("exact_aliases") or ()) + whole
            originals[id(copy)] = row
            row = copy
        pool.append(row)
    match = resolve(target, pool, hidden_choice_labels)
    back = lambda row: originals.get(id(row), row)
    return InteractionMatch(
        matched=back(match.matched) if match.matched else None,
        ambiguous=[back(row) for row in match.ambiguous] if match.ambiguous else match.ambiguous,
        exact=match.exact)



# ---------------------------------------------------------------------------
# UI Inspector formatting
# ---------------------------------------------------------------------------

def _format_inspect_result(data: dict, colour: bool = True, verify: bool = False,
                           focus_only: bool = False) -> str:
    """Format the inspect command_result into human-readable text."""
    data = render_game_fields(data)
    lines: list[str] = []
    header = "=== UI INSPECT ==="
    lines.append(_cyan(header) if colour else header)

    sw = data.get("screen_width", 0)
    sh = data.get("screen_height", 0)
    lines.append(f"  Resolution: {sw}x{sh}")

    # Screens.
    if not focus_only:
        screens = data.get("screens", [])
        lines.append("")
        lines.append(f"SCREENS ({len(screens)} active):")
        if not screens:
            lines.append("  (none)")
        for s in screens:
            tag = s.get("tag", "?")
            zo = s.get("zorder", 0)
            flags = []
            if s.get("modal"):
                flags.append("modal")
            if s.get("transient"):
                flags.append("transient")
            flag_str = "  " + " ".join(flags) if flags else ""
            lines.append(f"  {tag:<24s} zorder={zo}{flag_str}")

    # Focus list (clickable regions).
    focus_list = data.get("focus_list", [])
    lines.append("")
    lines.append(f"CLICKABLE REGIONS ({len(focus_list)}):")
    if not focus_list:
        lines.append("  (none \u2014 focus list empty)")
    else:
        # Group by screen.
        by_screen: dict[str, list] = {}
        for i, item in enumerate(focus_list):
            scr = item.get("screen", "")
            by_screen.setdefault(scr, []).append((i, item))

        idx = 0
        for scr, items in by_screen.items():
            scr_header = f"  [{scr or '?'}]"
            lines.append(_dim(scr_header) if colour else scr_header)
            for _, item in items:
                idx += 1
                label = item.get("label", "")
                action = item.get("action_type", "")
                x, y = item.get("x", 0), item.get("y", 0)
                w, h = item.get("w", 0), item.get("h", 0)
                focused = item.get("is_focused", False)

                # Truncate long labels.
                disp_label = label if len(label) <= 50 else label[:47] + "..."
                focus_mark = "  *focused*" if focused else ""

                pos_str = f"@ ({x},{y}) {w}x{h}"
                line = f"    {idx}: \"{disp_label}\" ({action}) {pos_str}{focus_mark}"

                # Flag anomalies.
                anomalies = []
                if sw and sh:
                    if x + w < 0 or y + h < 0 or x > sw or y > sh:
                        anomalies.append("OFF-SCREEN")
                    if w >= sw - 10 and h >= sh - 10:
                        anomalies.append("FULL-SCREEN")
                if w < 5 or h < 5:
                    anomalies.append("TINY")
                if anomalies:
                    warn = " [" + ", ".join(anomalies) + "]"
                    line += (_red(warn) if colour else warn)
                lines.append(line)

    # Viewports.
    if not focus_only:
        viewports = data.get("viewports", [])
        if viewports:
            lines.append("")
            lines.append("VIEWPORTS:")
            for vp in viewports:
                scr = vp.get("screen", "?")
                pct = vp.get("scroll_percent", 0)
                val = vp.get("scroll_value", 0)
                rng = vp.get("scroll_range", 0)
                page = vp.get("scroll_page", 0)
                lines.append(f"  {scr}: scroll {pct}% (value={val}, range={rng}, page={page})")

    # Mouse.
    mouse = data.get("mouse", {})
    if mouse:
        mx = mouse.get("x", "?")
        my = mouse.get("y", "?")
        fl = mouse.get("focused_label", "")
        fs = mouse.get("focused_screen", "")
        if fl:
            lines.append("")
            lines.append(f"MOUSE: ({mx}, {my}) -> focused: \"{fl}\" [{fs}]")
        else:
            lines.append("")
            lines.append(f"MOUSE: ({mx}, {my}) -> no focus")

    # Cross-reference: scraped vs focus.
    if verify and not focus_only:
        scraped = data.get("scraped", {})
        scraped_buttons = scraped.get("buttons", [])
        scraped_screens = scraped.get("screens", [])

        lines.append("")
        verify_header = "SCRAPE vs FOCUS:"
        lines.append(_cyan(verify_header) if colour else verify_header)
        lines.append(f"  Scraped: {len(scraped_buttons)} buttons from {{{', '.join(scraped_screens)}}}")

        focus_screens = set(item.get("screen", "") for item in focus_list)
        lines.append(f"  Focus:   {len(focus_list)} clickable regions from {{{', '.join(sorted(focus_screens))}}}")

        # Match scraped buttons to focus entries by label substring.
        matched = 0
        unmatched_scraped = []
        for btn in scraped_buttons:
            btn_label = btn.get("label", "")
            found = False
            for fi in focus_list:
                fl_label = fi.get("label", "")
                if btn_label and fl_label and (btn_label in fl_label or fl_label in btn_label):
                    found = True
                    break
            if found:
                matched += 1
            else:
                unmatched_scraped.append(btn_label)

        # Focus entries not in scrape.
        focus_labels = set(fi.get("label", "") for fi in focus_list if fi.get("label"))
        scraped_labels = set(b.get("label", "") for b in scraped_buttons if b.get("label"))
        extra_focus = []
        for fl_label in focus_labels:
            if not any(fl_label in sl or sl in fl_label for sl in scraped_labels):
                extra_focus.append(fl_label)

        lines.append(f"  Match:   {matched}/{len(scraped_buttons)} scraped buttons found in focus list")

        if unmatched_scraped:
            warn = f"  Missing: {len(unmatched_scraped)} scraped buttons NOT in focus list:"
            lines.append(_red(warn) if colour else warn)
            for lbl in unmatched_scraped[:10]:
                disp = lbl if len(lbl) <= 60 else lbl[:57] + "..."
                lines.append(f"    - \"{disp}\"")
        if extra_focus:
            lines.append(f"  Extra:   {len(extra_focus)} focus regions not in scrape")
            for lbl in extra_focus[:10]:
                disp = lbl if len(lbl) <= 60 else lbl[:57] + "..."
                lines.append(f"    + \"{disp}\"")

    failure_lines = _inspect_failure_lines(data)
    if failure_lines:
        lines.append("")
        lines.append(_red("SHIM FAILURES:") if colour else "SHIM FAILURES:")
        lines.extend(failure_lines)
    return "\n".join(lines)


INSPECT_FAILURE_KEYS = ("observer_failures", "adapter_hook_failures", "adapter_api_failures")


def _inspect_failure_lines(data: dict) -> list[str]:
    """One line per bounded shim failure record (observers, adapter hooks, adapter API)."""
    lines = []
    for row in data.get("observer_failures") or ():
        if isinstance(row, dict):
            lines.append(f"  observer {row.get('name')}: failed {row.get('count')} time(s), "
                         f"last {row.get('last_error')}")
    for row in data.get("adapter_hook_failures") or ():
        if isinstance(row, dict):
            lines.append(f"  adapter {row.get('hook')} {row.get('callback')}: {row.get('reason')}")
    for row in data.get("adapter_api_failures") or ():
        if isinstance(row, dict):
            lines.append(f"  adapter {row.get('adapter')} disabled: {row.get('reason')} "
                         f"(requires shim API {row.get('required')}, available {row.get('available')})")
    return lines


# ---------------------------------------------------------------------------
# Label and interaction normalization shared with the handler layer
# ---------------------------------------------------------------------------

def _normalize_label(s: str) -> str:
    """Normalize a label for comparison — fold quotes, strip bullets, collapse whitespace.

    Also strips all quote characters entirely so the agent can match
    'Thank you' against the game's "Thank you" without caring about
    punctuation.
    """
    import re
    for ch in "\u201c\u201d\u201e\u201f\u2033":
        s = s.replace(ch, '"')
    for ch in "\u2018\u2019\u201a\u201b\u2032":
        s = s.replace(ch, "'")
    s = s.replace("\u2014", "-").replace("\u2013", "-")
    s = s.replace("\u2026", "...")
    s = re.sub(r"^[\s\u2022\u25cf\u25e6\u2023\-\*]+", "", s)
    s = re.sub(r"^\d+[\.\)]\s*", "", s)
    # Drop all straight quotes so 'Thank you' == "Thank you".
    s = s.replace('"', "").replace("'", "")
    s = re.sub(r"\s+", " ", s).strip().lower()
    return s


def _choice_interactions(state: dict) -> list[dict]:
    return [
        interaction for interaction in (state.get("interactions") or [])
        if isinstance(interaction, dict)
        and (
            interaction.get("source") == "choice"
            or interaction.get("type") == "choice"
        )
    ]


def _raw_pending_labels(pending: dict | None) -> list[str]:
    """Normalize the actionable labels carried by private request metadata."""
    if not isinstance(pending, dict):
        return []
    labels = []
    for choice in pending.get("choices") or []:
        label = (
            choice.get("label") or choice.get("caption")
            if isinstance(choice, dict) else choice
        )
        if str(label or "").strip():
            labels.append(_normalize_label(str(label).strip()))
    return labels
