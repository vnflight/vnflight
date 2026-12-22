"""Collapsible screen sections in the replies that show the screen.

Replies list the screen's buttons under named sections (``--- MAP ---``).
A reply may show a section closed: its header and one line of game
information (item count, selection). Act, wait, state and every other
reply that ends with the screen (load, back, ...) fold alike. The ``sections`` tool
shows a section's rows without clicking anything and sets which sections
later replies fold. See docs/DESIGN_TREE_SECTIONS.md.

The reader's view lives on the client as ``section_view``, per game:

- ``open``: the reader's own open/close choices, keyed by the displayed
  header; a section not listed uses its adapter default.
- ``seen``: a digest of each section (by category) as it was last delivered
  to this reader, in full or folded. A closed section that changed since is
  shown again instead of being folded away.
"""
from __future__ import annotations

import hashlib
from typing import Any

from .format import (
    BUTTON_BLOCK_FIELDS,
    PresentedSurface,
    _json_button_summary,
    format_categorized_buttons,
    get_category_meta,
)
from .render_text import render_game_label

COLLAPSE_VALUES = ("open", "closed", "never")
# The replies that end with the screen: one fold rule for all three.
FOLDING_TOOLS = ("act", "wait", "state", "load", "back", "back_all", "input_text", "adjust", "drag",
                 "advance", "rewind", "replay")
SECTION_ARGUMENTS = ("show", "open", "close")
_QUIET_HIDDEN = ("navigation", "info")
# Bounds on the reader's arguments: names are short headers, and a call
# names a handful of them.
_MAX_NAMES = 32
_MAX_NAME_LENGTH = 200
_VIEW_PARTS = ("open", "seen", "reveal")


def section_arguments(params: dict):
    """The reader's ``show``/``open``/``close`` names, or an error text.

    Returns ``(names, error)``. An empty value ("", whitespace, []) counts
    as absent: clients fill optional arguments with them.
    """
    unknown = sorted(key for key in params
                     if not str(key).startswith("_") and key not in SECTION_ARGUMENTS + ("format",))
    if unknown:
        # A misspelled or retired argument (toggle) must not leave the call
        # half-applied.
        return None, ("Unknown argument {}; sections takes show, open and close.".format(
            ", ".join(repr(key) for key in unknown)))
    requested = {}
    for key in SECTION_ARGUMENTS:
        value = params.get(key)
        if value is None:
            continue
        names = [value] if isinstance(value, str) else value
        if not isinstance(names, list) or len(names) > _MAX_NAMES or not all(
                isinstance(name, str) and len(name) <= _MAX_NAME_LENGTH for name in names):
            return None, ("{} must be a section name or a list of section names, "
                          "as their headers read.".format(key))
        names = [name.strip() for name in names if name.strip()]
        if names:
            requested[key] = names
    return requested, None


def _section_key(text: str) -> str:
    return " ".join(str(text).split()).casefold()


def short_name(header: str) -> str:
    """The header without a trailing parenthetical hint.

    ``MORNING CATEGORIES (act "Morning category: <name>")`` is named
    ``MORNING CATEGORIES``; a header without such a hint is its own name.
    """
    header = str(header).strip()
    if header.endswith(")") and " (" in header:
        head = header.split(" (", 1)[0].strip()
        if head:
            return head
    return header


def _section_game(client) -> str:
    """The reserved game's identity, or "" when the session has none."""
    try:
        binding = client.credential.binding
        game = client.session_runtime.document["reservations"].get(
            binding.game_launch_id, {}).get("game_id")
    except Exception:
        game = None
    from .game_ids import game_identity_key
    return game_identity_key(game) if isinstance(game, str) and game else ""


def _empty_view() -> dict:
    return {part: {} for part in _VIEW_PARTS}


def section_view(client) -> dict:
    view = getattr(client, "section_view", None)
    if not (isinstance(view, dict) and all(isinstance(view.get(part), dict) for part in _VIEW_PARTS)):
        view = _empty_view()
        try:
            client.section_view = view
        except Exception:
            pass
    return view


def restore_section_view(client, saved) -> None:
    """Restore a persisted view; anything malformed starts fresh."""
    view = _empty_view()
    if isinstance(saved, dict):
        for part in _VIEW_PARTS:
            games = saved.get(part)
            if not isinstance(games, dict):
                continue
            for game, value in games.items():
                if not isinstance(game, str) or not isinstance(value, dict):
                    continue
                kind = str if part == "seen" else bool
                view[part][game] = {k: v for k, v in value.items()
                                    if isinstance(k, str) and isinstance(v, kind)}
    client.section_view = view


def _shown_categories(result: dict):
    """The data, category metadata and categories a reply rendered.

    Returns None unless re-rendering the reply's own surface reproduces its
    ``buttons`` exactly: a section is folded or recorded only when it is
    known to be what the reader got.
    """
    data = result.get("_data")
    buttons = result.get("buttons")
    if not isinstance(data, dict) or not buttons:
        return None
    try:
        surface = PresentedSurface(data)
    except Exception:
        return None
    cats = surface.buttons
    if not cats:
        return None
    extra = surface.categories
    if isinstance(buttons, str):
        quiet = {cat: rows for cat, rows in cats.items() if cat not in _QUIET_HIDDEN}
        for candidate in (cats, quiet):
            if candidate and format_categorized_buttons(candidate, extra) == buttons:
                return data, extra, candidate
        return None
    if isinstance(buttons, dict) and buttons == _json_button_summary(cats):
        return data, extra, cats
    return None




def section_header(cat: str, extra) -> str:
    """The header as the reader sees it (game markup removed)."""
    meta, _ = get_category_meta(extra)
    return render_game_label(meta.get(cat, (cat.upper(), None, False))[0])


def _collapse_default(cat: str, extra) -> str:
    value = ((extra or {}).get(cat) or {}).get("collapse") if isinstance(extra, dict) else None
    return value if value in COLLAPSE_VALUES else "open"


def _section_digest(cat: str, rows: list, extra) -> str:
    """What the reader sees of a section, apart from its selection and its
    global numbers: a row added above it moves its numbers, not its rows."""
    text = format_categorized_buttons(
        {cat: [{key: value for key, value in dict(row, is_selected=False).items()
                if key != "display_index"} for row in rows]}, extra)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


def _known_sections(cats, extra) -> dict:
    """{displayed header key: [category, displayed header, collapse]} of the
    sections a screen shows."""
    known = {}
    for cat in cats:
        header = section_header(cat, extra)
        key = _section_key(header)
        # Two sections may share a header: a name can then not tell them
        # apart, and resolving it is refused rather than picking one.
        known[key if key not in known else (key, cat)] = [cat, header, _collapse_default(cat, extra)]
    return known


def _find_section(known: dict, name: str):
    """Rows of ``known`` named by ``name`` (the header, or its short name)."""
    wanted = _section_key(name)
    found = [row for key, row in known.items() if wanted == (key[0] if isinstance(key, tuple) else key)]
    if not found and wanted.endswith(" (closed)"):
        wanted = wanted[:-len(" (closed)")]
        found = [row for row in known.values() if wanted == _section_key(row[1])]
    return found or [row for row in known.values() if wanted == _section_key(short_name(row[1]))]


def display_names(headers) -> dict:
    """A header's display name: its short name when no other header shares it."""
    resolved = [(header, short_name(header)) for header in headers]
    counts: dict[str, int] = {}
    for _header, short in resolved:
        key = _section_key(short)
        counts[key] = counts.get(key, 0) + 1
    return {
        header: (short if counts[_section_key(short)] == 1 else header)
        for header, short in resolved
    }


def _is_open(view_open: dict, header: str, collapse: str) -> bool:
    return collapse == "never" or view_open.get(_section_key(header), collapse != "closed")


def present_sections(ctx, name: str, result: Any) -> None:
    """Fold a reply's screen, and any copy of it the reply nests.

    A raw command's receipt carried the screen twice, at its top level and
    inside its nested ``wait``: the reply shows it once, folded.
    """
    nested = result.get("wait") if isinstance(result, dict) else None
    twin = (isinstance(nested, dict) and bool(nested.get("buttons"))
            and nested.get("buttons") == result.get("buttons"))
    if (isinstance(nested, dict) and not result.get("buttons") and nested.get("buttons")
            and isinstance(nested.get("_data"), dict)):
        # Only the nested copy shows the screen: fold it, and record its
        # folded rows as the reply's.
        _present_sections(ctx, name, nested)
        for key in ("_closed_sections", "_buttons_categorized", "_data"):
            if key in nested and key not in result:
                result[key] = nested[key]
        return
    _present_sections(ctx, name, result)
    if twin:
        for key in BUTTON_BLOCK_FIELDS:
            nested.pop(key, None)


def _present_sections(ctx, name: str, result: Any) -> None:
    """Fold closed sections of a reply and remember what was delivered.

    Runs once per public reply, before its numbered table is published, so
    the table holds only rows the reader was shown. Every tool's reply
    records the sections it showed; every reply that ends with the screen
    folds (FOLDING_TOOLS), one rule for all of them.
    """
    if not isinstance(result, dict) or name == "sections":
        return  # A sections reply records what it showed itself.
    client = ctx.client
    view = section_view(client)
    game = _section_game(client)
    view_open = view["open"].setdefault(game, {})
    seen = view["seen"].setdefault(game, {})
    shown_full = _shown_categories(result)
    if shown_full is None:
        return
    data, extra, cats = shown_full
    headers = {cat: section_header(cat, extra) for cat in cats}
    names = display_names(headers.values())
    # Sections a sections read listed without granting their numbers (no
    # table could stand): the next screen reply lists them once more, so the
    # read it points to grants them.
    reveal = view["reveal"].pop(game, {}) if name in FOLDING_TOOLS else {}
    folded, closed, changed = {}, [], []
    for cat, rows in cats.items():
        header = headers[cat]
        digest = _section_digest(cat, rows, extra)
        if name not in FOLDING_TOOLS or _is_open(view_open, header, _collapse_default(cat, extra)):
            seen[cat] = digest
            continue
        if reveal.get(cat):
            folded[cat] = {"title": names[header], "rows": True}
            seen[cat] = digest
            continue
        if cat in seen and seen[cat] != digest:
            # Changed since this reader last got it: show it, marked.
            folded[cat] = "changed"
            seen[cat] = digest
            changed.append(names[header])
            continue
        # The folded lines deliver this version too: a later change to the
        # rows they stand for shows the section again.
        seen[cat] = digest
        selected = [render_game_label(row.get("label") or "") for row in rows
                    if row.get("is_selected") is True]
        info = "{} item{}".format(len(rows), "" if len(rows) == 1 else "s")
        if selected:
            info += ", selected: " + ", ".join(selected)
        folded[cat] = {"title": names[header], "lines": [info]}
        closed.append(dict(cat=cat, section=names[header], header=header, items=len(rows),
                           selected=selected,
                           members=[{"number": row.get("display_index"), "id": row.get("id"),
                                     "label": row.get("label")} for row in rows]))
    if not folded:
        return
    if closed:
        # The renderer's record of the rows it emitted: a folded section
        # emits its count, not its rows.
        folded_cats = {row["cat"] for row in closed}
        recorded = result.get("_buttons_categorized")
        if isinstance(recorded, dict):
            result["_buttons_categorized"] = {cat: rows for cat, rows in recorded.items()
                                              if cat not in folded_cats}
    if isinstance(result["buttons"], str):
        result["buttons"] = format_categorized_buttons(cats, extra, folded=folded)
    else:
        hidden_cats = {row["cat"] for row in closed}
        result["buttons"] = {cat: labels for cat, labels in result["buttons"].items()
                             if cat not in hidden_cats}
        listed = [
            {"section": row["section"], "items": row["items"], "selected": row["selected"]}
            for row in closed
        ] + [{"section": section, "changed": True} for section in changed]
        if listed:
            result["closed_sections"] = listed
    if closed:
        hidden = {member["number"] for row in closed for member in row["members"]
                  if type(member["number"]) is int}
        if isinstance(result.get("controls"), list):
            result["controls"] = [row for row in result["controls"]
                                  if not (isinstance(row, dict) and row.get("section") == "buttons"
                                          and row.get("number") in hidden)]
        result["_closed_sections"] = [
            {"cat": row["cat"], "section": row["section"], "header": row["header"],
             "members": row["members"]} for row in closed]


def _quoted_names(names) -> str:
    return ", ".join('"{}"'.format(name) for name in names)


def show_sections(client, fresh: dict, requested: dict, fmt: str) -> dict:
    """sections(show=, open=, close=) against the screen a private state read
    (``fresh``) shows: record the reader's choices and render the rows asked
    for, with their screen numbers. Nothing is clicked.

    Every name is checked before anything changes: a refusal changes
    nothing. The reply carries ``_sections_shown``, {category: numbers of
    its rows}, and ``_sections_unshown``, every other section of the screen
    shaped like a folded one, for the caller's numbered table.
    """
    from .action_outcome import refusal
    shown = _shown_categories(fresh) if isinstance(fresh, dict) else None
    if shown is None:
        return refusal("no_sections", "The current screen shows no sections; nothing was shown or changed.")
    _data, extra, cats = shown
    headers = {cat: section_header(cat, extra) for cat in cats}
    names = display_names(headers.values())
    known = _known_sections(cats, extra)
    picked = {}
    missing = []
    for action in SECTION_ARGUMENTS:
        for name in requested.get(action, ()):
            found = _find_section(known, name)
            if not found:
                if action == "open":
                    if name not in missing:
                        missing.append(name)
                    continue
                return refusal("unknown_section", 'No section named "{}" on this screen. Its sections: {}.'.format(
                    name, _quoted_names(names[headers[cat]] for cat in cats)))
            if len(found) > 1 and len({_section_key(row[1]) for row in found}) == 1:
                return refusal("ambiguous_section",
                               '"{}" names {} sections with the same header; they cannot be told apart '
                               'by name.'.format(name, len(found)))
            if len(found) > 1:
                return refusal("ambiguous_section", '"{}" names more than one section: {}. Use the full name.'.format(
                    name, _quoted_names(row[1] for row in found)))
            cat, header, collapse = found[0]
            if action == "close" and collapse == "never":
                return refusal("section_always_shown",
                               '"{}" is always shown; it cannot be closed.'.format(names[header]))
            if cat not in picked.setdefault(action, []):
                picked[action].append(cat)
    if missing and not picked:
        return refusal("unknown_section", 'No section named {} on this screen. Its sections: {}.'.format(
            _quoted_names(missing), _quoted_names(names[headers[cat]] for cat in cats)))
    both = [cat for cat in picked.get("open", ()) if cat in picked.get("close", ())]
    if both:
        return refusal("invalid_arguments",
                       '"{}" cannot be both opened and closed.'.format(names[headers[both[0]]]))
    view = section_view(client)
    game = _section_game(client)
    view_open = view["open"].setdefault(game, {})
    seen = view["seen"].setdefault(game, {})
    reveal = view["reveal"].get(game, {})
    for action, value in (("open", True), ("close", False)):
        for cat in picked.get(action, ()):
            view_open[_section_key(headers[cat])] = value
            # An explicit choice replaces a once-only reveal of the section.
            reveal.pop(cat, None)
    result = {}
    notes = []
    if picked.get("open"):
        notes.append("Replies show {} in full from now on.".format(
            _quoted_names(names[headers[cat]] for cat in picked["open"])))
    if missing:
        notes.append("Not on this screen, left unchanged: {}.".format(_quoted_names(missing)))
    if picked.get("close"):
        notes.append("Replies fold {} from now on.".format(
            _quoted_names(names[headers[cat]] for cat in picked["close"])))
    if notes:
        result["note"] = " ".join(notes)
    rows = {cat: cat_rows for cat, cat_rows in cats.items()
            if cat in picked.get("show", ()) or cat in picked.get("open", ())}
    if rows:
        if fmt == "json":
            result["buttons"] = _json_button_summary(rows)
        else:
            folded = {cat: {"title": names[headers[cat]], "rows": True} for cat in rows
                      if not _is_open(view_open, headers[cat], _collapse_default(cat, extra))}
            result["buttons"] = format_categorized_buttons(rows, extra, folded=folded)
        for cat, cat_rows in rows.items():
            # Delivered: a closed section folds again from this version.
            seen[cat] = _section_digest(cat, cat_rows, extra)
    result["_sections_shown"] = {cat: [row.get("display_index") for row in cat_rows
                                       if type(row.get("display_index")) is int]
                                 for cat, cat_rows in rows.items()}
    # Every row this reply did not show, by section (including any the text
    # render left out): the reader has not seen them.
    every = PresentedSurface(_data).buttons
    every_names = display_names(section_header(cat, extra) for cat in every)
    result["_sections_unshown"] = [
        {"cat": cat, "section": every_names[section_header(cat, extra)],
         "header": section_header(cat, extra),
         "members": [{"number": row.get("display_index"), "id": row.get("id"), "label": row.get("label")}
                     for row in cat_rows]}
        for cat, cat_rows in every.items() if cat not in rows and cat_rows]
    return result
