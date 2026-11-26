"""Render game-owned text without giving it terminal or response structure.

These helpers operate only when producing text. Wire values, control bindings,
JSON data and engine markup conversion remain owned by their existing layers.

Terminal instructions are always removed and a label always occupies one row.
The "  | " indent on continuation lines of game text, which also quotes lines
resembling vnflight's own markers, is a prompt-injection guard for untrusted
games; it is off unless the operator sets VNFLIGHT_GAME_TEXT_GUARD=1 (owner
decision, Nov 5 2026). Off, game text keeps the lines the game wrote.
"""
import os
import re

from .target_matching import control_label_visible_text

_TEXT_RESERVED_LINE = re.compile(
    r"^[\s\u200c\u200d]*(?:---|\[(?:vnflight|Game |Notification|user|chose|you chose|you entered|menu ended|continued|revised)"
    r"|\d+\s*:)", re.IGNORECASE)


def display_number(value, *, signed=False):
    """A number as the agent reads it: never in exponent form where avoidable.

    ``%g`` printed a gold delta as "+1.23457e+06". Integral
    values (and bools, as ``%g`` printed them) print exactly; other reals
    keep the short ``g`` form ("2.5") unless that needs an exponent, then
    their shortest decimal digits. Beyond 1e21 or below 1e-9 a positional
    form stops being readable and Python's shortest repr is used.
    """
    import numbers
    from decimal import Decimal
    if not isinstance(value, (numbers.Real, Decimal)):
        return str(value)
    sign = "+" if signed and value >= 0 else ""
    if isinstance(value, numbers.Integral):
        return sign + str(int(value))
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return sign + str(value)
    if number != number or number in (float("inf"), float("-inf")):
        return sign + str(number)
    if number.is_integer() and abs(number) < 1e21:
        return sign + str(int(number))
    text = format(number, "g")
    if "e" in text:
        if 1e-9 <= abs(number) < 1e21:
            text = format(Decimal(repr(number)), "f")
        else:
            text = repr(number)
    return sign + text


def game_text_guard():
    """Whether game text that resembles generated markers is quoted."""
    return os.environ.get("VNFLIGHT_GAME_TEXT_GUARD", "").strip().lower() in ("1", "true", "yes", "on")


def terminal_text(value):
    """Remove terminal instructions, retaining visible Unicode and line breaks."""
    return control_label_visible_text(str(value))


def render_game_label(value):
    """One displayed label occupies exactly one response row."""
    return " ".join(terminal_text(value).split())


def render_game_label_lines(value):
    """A label's own lines, for renderers that indent continuations under it.

    A game can draw one control with a multi-line caption (StP's three
    bulleted actions under one button). Each line is a flattened label row.
    With VNFLIGHT_GAME_TEXT_GUARD=1, a continuation that resembles a generated
    marker ("4: ...", "---") is quoted, so it cannot pass for a control or
    section of its own; by default it is shown as the game wrote it.
    """
    lines = [render_game_label(line) for line in terminal_text(value).split("\n")]
    lines = [line for line in lines if line] or [render_game_label(value)]
    if not game_text_guard():
        return lines
    return [line if index == 0 or not _reserved(line) else "| " + line
            for index, line in enumerate(lines)]


def render_speaker(value):
    """A speaker name on one row; with the guard, one that reads as a marker is quoted.

    "[user]" and "[vnflight: ...]" are generated markers, so a character
    named "user" or "vnflight: game ended" must not render as one.
    """
    name = render_game_label(value)
    lowered = name.lower()
    if game_text_guard() and (lowered == "user" or lowered.startswith("vnflight") or _reserved(name)):
        return "| " + name
    return name


def label_row_lines(prefix, value, suffix=""):
    """``prefix + label + suffix`` with continuation lines aligned under the label."""
    lines = render_game_label_lines(value)
    indent = " " * len(prefix)
    rows = [prefix + lines[0]] + [indent + line for line in lines[1:]]
    rows[-1] += suffix
    return rows


def _reserved(line):
    """Invisible characters display nothing and never separate a marker.

    Test the line with every format (Cf), combining (Mn/Me) and variation
    selector removed: joiners, VS1-VS256, CGJ, tag characters, ALM, MVS.
    """
    return _TEXT_RESERVED_LINE.match(_visible_characters(line)) is not None


def _visible_characters(line):
    """*line* without format (Cf), combining (Mn/Me) and blank filler characters."""
    import unicodedata
    return u"".join(char for char in line
                    if unicodedata.category(char) not in ("Cf", "Mn", "Me")
                    and char not in u"\u115f\u1160\u3164\uffa0")  # Hangul fillers render blank


def displays_nothing(value):
    """A label made only of blanks and invisible characters shows no text."""
    return not _visible_characters(render_game_label(value)).strip()


def render_game_text(value):
    """Indent continuations and quote text that resembles a generated marker (guard only)."""
    if not game_text_guard():
        return terminal_text(value)
    lines = terminal_text(value).split("\n")
    return "\n".join(
        line if not line.strip() or line.startswith("  | ") or (index == 0 and not _reserved(line))
        else "  | " + line
        for index, line in enumerate(lines))


_TEXT_BLOCK_FIELDS = frozenset(("text", "what", "append_text", "texts", "prompt", "error", "message"))


def render_game_fields(value, field=None):
    """Copy display fields for string-only renderers; never mutate their input."""
    if isinstance(value, dict):
        return {key: render_game_fields(item, key) for key, item in value.items()}
    if isinstance(value, list):
        return [render_game_fields(item, field) for item in value]
    if isinstance(value, tuple):
        return tuple(render_game_fields(item, field) for item in value)
    if isinstance(value, str):
        if field in _TEXT_BLOCK_FIELDS:
            return render_game_text(value)
        return render_game_label(value)
    return value
