"""Anomaly, button-category, interaction formatting, and target-matching helpers."""

from __future__ import annotations

import re
import time
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from .lifecycle import (
    actions_are_disabled, item_is_default_focus_chrome, item_is_disabled,
)
from .target_matching import match_control_label
from .render_text import (
    render_game_fields, render_game_label, render_game_text,
)
from .format_primitives import (
    Slot,
    tool_ref,
    control_display_lines,
    choice_line_suffix,
    _yellow,
    _dim,
    _bold,
    _display_text,
    _interaction_is_story_choice_candidate,
    _button_category_value,
    _button_display_label,
    _mark_disabled,
    _normalize_label,
)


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
        forms = [u"%d%s %s" % (number, mark, text) for text in shown for mark in (":", ".")]
        lines.setdefault(_shown_label_key(label), []).append((choice, forms))
    return lines


def _same_numbered_choice(choice: dict, row: dict) -> bool:
    """Resolve a repeated label only when the available identities agree."""
    cid = choice.get("id")
    index = row.get("choice_index", row.get("index"))
    if cid is not None and row.get("id") != cid:
        return False
    if index is not None and (type(index) is not int or index != choice["index"]):
        return False
    if choice.get("annotation") and row.get("annotation"):
        if _shown_label_key(choice["annotation"]) != _shown_label_key(row["annotation"]):
            return False
    return cid is not None or index is not None


def resolve_with_shown_choices(resolve, target: str, interactions: list, choices: list,
                               hidden_choice_labels: Optional[Set[str]] = None,
                               printed: Optional[list] = None) -> "InteractionMatch":
    """Resolve ``target`` once, with each row also answering to the annotated
    forms its choice was printed in. Matched rows are the caller's own.

    A row with its own annotation was printed with that one (the matcher
    already knows it), so a same-label sibling's note never names it.
    ``printed`` holds the reply's numbered choice rows: "2: Go right" and
    "2. Go right" name the choice row printed there, whole only (like an
    id). Same-label rows need a unique binding for each line. Interaction
    order is not evidence of which numbered option the player saw.
    """
    names = shown_choice_aliases(choices)
    lines = _printed_choice_lines(printed)
    key = lambda row: _shown_label_key(row.get("display_label") or row.get("label") or "")
    is_choice = lambda row: row.get("source") == "choice" or (
        row.get("type") == "choice" and row.get("source") not in ("button", "screen"))
    numbered = {}
    for label_key, label_lines in lines.items():
        rows = [row for row in interactions or [] if is_choice(row) and key(row) == label_key
                and not item_is_disabled(row) and not row.get("caption")]
        if len(rows) != len(label_lines):
            continue
        if len(rows) == 1:
            numbered[id(rows[0])] = label_lines[0][1]
            continue
        bindings = {}
        for choice, forms in label_lines:
            matches = [row for row in rows if _same_numbered_choice(choice, row)]
            if len(matches) != 1 or id(matches[0]) in bindings:
                break
            bindings[id(matches[0])] = forms
        else:
            numbered.update(bindings)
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
