"""CLI event-stream and UI-inspector text formatting helpers."""

from __future__ import annotations

from .presentation import continuation_text
import json
import re
import time
from typing import Dict, List, Optional, Set
from .lifecycle import item_is_disabled
from .render_text import (
    label_row_lines, render_game_fields, render_game_label, render_speaker, terminal_text,
)
from .format_primitives import (
    choice_line_suffix,
    _green,
    _yellow,
    _red,
    _cyan,
    _dim,
    _bold,
    _display_text,
    _normalize_input_prompt,
)
from .interaction_format import (
    act_call,
    _categorize_button,
    format_screen_buttons,
    format_interactions,
)
from .surface_format import (
    _auto_skipped_disabled_choices,
    _build_pending,
    _no_enabled_choices_guidance,
    _is_suppressed_pending_action,
    _is_suppressed_pending_choice,
    _format_pending_action_groups,
    PresentedSurface,
    format_categorized_buttons,
    _inventory_display_names,
)
from .wait_format import (
    _delivery_gap_text,
    _without_late,
    LIFECYCLE_ROW_TYPES,
    ENDING_ROW_TYPE,
    _timeline_boundary_text,
    build_wait_data,
    _control_notice_text,
    _late_command_result_shown,
    _late_command_result_text,
)
from .state_format import (
    build_state_data,
)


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
