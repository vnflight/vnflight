"""Low-level interface, colour, tool-reference, and control-label formatting primitives."""

from __future__ import annotations

import json
import platform
import re
import sys
from typing import Any, Iterable
from .lifecycle import (
    item_is_default_focus_chrome,
    item_is_disabled,
)
from .shim_schema import (
    INPUT_OPERATION_FIELDS,
    CONTROL_DESCRIPTION_FIELDS,
)
from .render_text import render_game_label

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


def _shell_quoted(value: str) -> str:
    """One shell word; a label's own quotes, $ or backquotes reach the CLI as written."""
    if not any(char in value for char in '"$`\\'):
        return '"{}"'.format(value)
    if "'" not in value:
        return "'{}'".format(value)  # Literal in POSIX shells and PowerShell.
    # Inside double quotes a backslash is literal unless it precedes one of these.
    return '"{}"'.format(re.sub(r'(["$`]|\\(?=["$`\\]|$))', r'\\\1', value))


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
    positionals = [_shell_quoted(value) if isinstance(value, str) and not isinstance(value, Slot) else str(value)
                   for value in args]
    late_positionals = any(option_like(value) for value in args)
    if not late_positionals:
        parts += positionals
    for key, value in kwargs.items():
        if key in _CLI_DROPPED_ARGS.get(name, ()):
            continue
        if key in _CLI_WORD_ARGS.get(name, ()):
            parts += [key, "SECTION" if value is Ellipsis else _shell_quoted(str(value))]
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
