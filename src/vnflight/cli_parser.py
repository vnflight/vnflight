"""CLI argument parser definitions, post-subcommand flag folding, and help grouping."""

from __future__ import annotations

import argparse
import copy
import json
import time
from typing import List, Optional
from .lib import DEFAULT_BRIDGE_URL


# Subcommands that must not receive the common override copies: they
# define their own --bridge/--slot with distinct semantics.
_NO_COMMON_OVERRIDE_SUBCOMMANDS = {"mcp", "bridge"}


# (sub_dest, global_dest) pairs for post-subcommand copies of common
# global flags.  Distinct dests are load-bearing (the 3c17347 pattern):
# a subparser argument sharing the global dest would apply its default
# and clobber the value the main parser already parsed
# ("vnflight.py --slot 1 state" must keep working).
_COMMON_OVERRIDE_DESTS = (
    ("sub_target_slot", "target_slot"),
    ("sub_bridge", "bridge"),
    ("sub_quiet", "quiet"),
    ("sub_json", "json"),
    ("sub_debug_json", "debug_json"),
    ("sub_yes", "yes"),
)


def _add_common_override_args(
    sub_parser: argparse.ArgumentParser,
    *,
    bridge: bool = True,
) -> None:
    """Accept the common global flags AFTER the subcommand too.

    `vnflight.py state --slot 1` was an argparse error ("unrecognized
    arguments") because --slot & friends were global-only — an
    ergonomics trap since flags usually work in either position.
    """
    sub_parser.add_argument("--yes", dest="sub_yes", action="store_true", default=None,
                            help="Answer yes to confirmations (same as global --yes)")
    sub_parser.add_argument(
        "--slot",
        dest="sub_target_slot",
        default=None,
        help="Target a specific game slot (same as the global --slot)",
    )
    if bridge:
        sub_parser.add_argument(
            "--bridge",
            dest="sub_bridge",
            default=None,
            help="Bridge server URL (same as the global --bridge)",
        )
    sub_parser.add_argument(
        "--quiet",
        dest="sub_quiet",
        action="store_true",
        default=None,
        help="Suppress confirmation headers (same as the global --quiet)",
    )
    sub_parser.add_argument(
        "--json",
        dest="sub_json",
        action="store_true",
        default=None,
        help="Output structured JSON (same as the global --json)",
    )
    sub_parser.add_argument(
        "--debug-json",
        dest="sub_debug_json",
        action="store_true",
        default=None,
        help="Output the full JSON envelope (same as the global --debug-json)",
    )


def _merge_subcommand_override_flags(args: argparse.Namespace) -> None:
    """Fold post-subcommand flag copies into the global dests."""
    for sub_dest, dest in _COMMON_OVERRIDE_DESTS:
        value = getattr(args, sub_dest, None)
        if value is not None:
            setattr(args, dest, value)
    if getattr(args, "debug_json", False):
        # The full envelope is JSON output: every --json path applies.
        args.json = True


# Top-level help groups, mirroring docs/CLI.md.  Every registered verb must
# appear in exactly one group (tests/test_cli.py pins that); a verb left
# out lands in an "Ungrouped" section so it can never vanish from --help.
COMMAND_GROUPS: list = [
    ("Setup", ["games", "briefing", "install-shim", "fetch-mods", "launch",
               "stop", "delegate", "prompt", "mcp", "bridge"]),
    ("Playing", ["wait", "act", "adjust", "drag", "input", "state", "info", "sections", "choices", "saves", "save",
                 "load"]),
    ("Navigation and extras", ["back", "back_all", "advance", "rewind",
                               "replay", "autoplay", "cmd", "set", "history",
                               "screenshot", "progress"]),
    ("Diagnostics", ["slots", "claims", "poll", "reset", "resync", "inspect",
                     "save-scan", "recover"]),
]


def _format_command_groups(sub: argparse._SubParsersAction) -> str:
    """Render the registered verbs under COMMAND_GROUPS, argparse-aligned."""
    import textwrap

    helps = {action.dest: (action.help or "") for action in sub._choices_actions}
    grouped = {verb for _title, verbs in COMMAND_GROUPS for verb in verbs}
    groups = list(COMMAND_GROUPS)
    leftovers = [verb for verb in sub.choices if verb not in grouped]
    if leftovers:
        groups.append(("Ungrouped", leftovers))
    lines = ["commands:"]
    for title, verbs in groups:
        lines.append(f"  {title}:")
        for verb in verbs:
            if verb not in sub.choices:
                continue
            text = helps.get(verb, "")
            head = f"    {verb:<18}"
            if len(head) > 24:
                lines.append(head.rstrip())
                head = " " * 24
            lines.append(textwrap.fill(
                text, width=79, initial_indent=head,
                subsequent_indent=" " * 24) if text else head.rstrip())
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vnflight.py",
        usage="%(prog)s [global options] <command> ...",
        description="CLI tool for LLM agents to play Ren'Py visual novels.",
        epilog="Exit codes: 0 completed or accepted/pending; 1 refused/failed; 2 invalid CLI usage; 3 outcome unconfirmed. Never repeat an unconfirmed operation with a new identity.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    connection = parser.add_argument_group("Connection")
    output = parser.add_argument_group("Output")
    behaviour = parser.add_argument_group("Behaviour")

    connection.add_argument(
        "--bridge",
        default=None,
        help=f"Bridge server URL (default: {DEFAULT_BRIDGE_URL})",
    )
    connection.add_argument(
        "--slot",
        default=None,
        dest="target_slot",
        help=(
            "Target a specific game slot (slot ID or game_id). Use "
            "a game launch id already provisioned in the selected session."
        ),
    )
    for option in ("session-file", "admin-token-file", "launcher-token-file", "slot-token-file"):
        connection.add_argument("--" + option, default=None)
    connection.add_argument("--admin-override", action="store_true", help="Explicit audited operator override")
    connection.add_argument(
        "--games-dir", help="Project root holding vnflight.json (default: found next to the code)"
    )

    output.add_argument(
        "--json",
        action="store_true",
        help=(
            "Output structured JSON instead of human-readable text for the "
            "play and query verbs; setup verbs (install-shim, fetch-mods) "
            "always print text"
        ),
    )
    output.add_argument(
        "--debug-json",
        action="store_true",
        help=(
            "Like --json, but tool results keep the full JSON envelope "
            "(nonces, fingerprints, the transaction and the nested wait)"
        ),
    )
    output.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress confirmation headers and titles for a more serene experience",
    )
    output.add_argument(
        "--no-state", action="store_true",
        help="Don't persist the cursor or continuations, and skip the per-slot lock"
    )

    behaviour.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Automatically confirm all prompts (non-interactive mode)",
    )
    behaviour.add_argument(
        "--version", action="version", version=f"vnflight {VERSION}")
    behaviour.add_argument(
        "--trace-wait",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    # A child run by the MCP server words its guidance for the agent reading it.
    behaviour.add_argument(
        "--text-interface", choices=("cli", "mcp"), default=None, help=argparse.SUPPRESS)

    # The verb list is rendered grouped in the epilog (see COMMAND_GROUPS);
    # argparse's own flat listing is suppressed.  An unknown verb still gets
    # the standard "invalid choice ... (choose from ...)" error.
    sub = parser.add_subparsers(
        dest="command", metavar="<command>", help=argparse.SUPPRESS)

    # -- Game management --

    sub.add_parser("games", help="List available games")
    p_delegate = sub.add_parser("delegate", help="Provision an agent session from an operator reservation")
    p_delegate.add_argument("game")
    p_delegate.add_argument("--out-session-file", required=True)
    p_slots = sub.add_parser("slots", help="List active game slots on the bridge")
    p_slots.add_argument(
        "--reap-stale",
        action="store_true",
        help="Free ended slots and slots whose recorded game PID is no longer alive",
    )

    p_briefing = sub.add_parser("briefing", help="Show the spoiler-free briefing for a game")
    p_briefing.add_argument("game", help="Game ID (directory name)")

    p_launch = sub.add_parser("launch", help="Start the bridge server + Ren'Py game (a copy of the game "
                              "this session is already running is quit first; save before relaunching)")
    p_launch.add_argument(
        "game", help="Game ID (from vnflight.json or directory name)"
    )
    p_launch.add_argument(
        "--fast-forward",
        action="store_true",
        help="Enable fast-forward mode (instant text, no delays)",
    )
    p_launch.add_argument(
        "--no-auto",
        dest="auto",
        action="store_false",
        help="Leave auto-advance to the game's profile, for line-by-line play with advance",
    )
    p_launch.add_argument(
        "--wait",
        action="store_true",
        help="Wait for the game to reach a choice after launching",
    )
    p_launch.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Connection window in seconds, at most 900 (default: 30 direct, 90 store); --wait uses the remaining budget",
    )
    p_launch.add_argument(
        "--save-slot",
        default=None,
        help="Name for this playthrough's saves (e.g. 'agent_alice'): isolated saves, or for a Steam/GOG "
             "launch without isolated_launch, the owner of its saves in the shared folder",
    )
    p_launch.add_argument(
        "--debug",
        dest="shim_debug",
        action="store_true",
        default=None,
        help="Turn on the shim's command/action log for this launch "
             "(overrides the game's 'debug' config; files go to its "
             "'debug_logs' directory, with bounded files reused across launches)",
    )
    p_launch.add_argument(
        "--no-debug",
        dest="shim_debug",
        action="store_false",
        help="Turn the shim's debug log off for this launch",
    )
    p_launch.add_argument(
        "--defer-default-profile",
        action="store_true",
        help=argparse.SUPPRESS,
    )

    p_claims = sub.add_parser('claims', help='Operator: inspect launch claims or release a proven-dead owner')
    p_claims.add_argument('--all', action='store_true', help='Show individual claims across this OS account')
    p_claims.add_argument('--release', metavar='CLAIM_ID')
    p_claims.add_argument('--prune-project', metavar='PRIVATE_ROOT',
        help='Remove unclaimed generated project inputs while retaining saves and persistent data')
    p_claims.add_argument('--remove-storage', metavar='PRIVATE_ROOT',
                          help='Permanently remove this recorded, unclaimed private container, including its checkpoints')
    p_claims.add_argument('--abandon-unverified', action='store_true',
                          help='Operator assertion: an unidentifiable old launch is stopped; never releases a known-live owner')
    p_stop = sub.add_parser("stop", help="Stop an explicitly selected game or an owned empty bridge")
    p_stop.add_argument('--abandon-unverified', action='store_true',
                        help='Operator only: abandon one unverified cleanup obligation without signalling; releases its install claim')
    p_stop.add_argument("--bridge-only", action="store_true",
                        help="Stop this client's recorded bridge, only if it has no slots")
    p_stop.add_argument(
        "game",
        nargs="?",
        default=None,
        help="Game ID or slot to stop; omission never stops games",
    )

    p_fetch = sub.add_parser(
        "fetch-mods",
        help=(
            "Download a hash-verified adapter snapshot (with no URL and no "
            "--sha256: the one pinned under mods_snapshot in vnflight.json)"
        ),
    )
    p_fetch.add_argument(
        "url", nargs="?", default=None,
        help="HTTPS manifest URL from a trusted repository (default: the pinned snapshot)",
    )
    p_fetch.add_argument(
        "--sha256", default=None,
        help="Trusted manifest SHA-256 digest (required with a URL)",
    )
    p_fetch.add_argument("--output", required=True, help="New snapshot directory (must not exist)")

    p_install = sub.add_parser(
        "install-shim", help="Install the vnflight.rpy shim into a game"
    )
    p_install.add_argument(
        "game", help="Game ID (from vnflight.json or directory name/path)"
    )
    p_install.add_argument(
        "--always-on",
        action=argparse.BooleanOptionalAction, default=None,
        help="Patch the shim to be always enabled (for games that Steam, GOG Galaxy or another launcher starts)",
    )
    p_install.add_argument(
        "--no-mods",
        action="store_true",
        help="Install only the core shim, skip game-specific mods",
    )
    p_install.add_argument(
        "--create-game-dir",
        action="store_true",
        help=(
            "Create the game/ directory if the target has none. Without "
            "this flag a directory without game/ is refused, since it "
            "usually means the path is wrong."
        ),
    )

    p_prompt = sub.add_parser("prompt", help="Print a system prompt for an LLM agent")
    p_prompt.add_argument("game", help="Game ID (directory name)")

    # -- Gameplay --

    p_wait = sub.add_parser(
        "wait", help="Watch the story; stop when a choice is needed"
    )
    p_wait.add_argument("--action-nonce", help="Check an action by nonce. If admission is uncertain, wait may resend the original request and run it for the first time (unconfirmed: exit 3).")
    p_wait.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Total budget in seconds (plain wait defaults to the story cap, normally 240 s)",
    )
    p_wait.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Include scene/show/hide and metadata events",
    )
    p_wait.add_argument(
        "--diag",
        action="store_true",
        help="With --json, also include raw current-window events as diag_events",
    )
    p_wait.add_argument(
        "--continue-after-ending",
        action="store_true",
        help="Keep watching after an ending is delivered (a closed stream still stops)",
    )

    p_autoplay = sub.add_parser(
        "autoplay", help="Enable auto-advance and watch the story unfold"
    )
    p_autoplay.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Event-wait budget in seconds; final screen settling may add time (default: none)",
    )

    p_poll = sub.add_parser(
        "poll",
        help="Diagnostic raw bridge event poll since last cursor",
        description=(
            "Poll raw bridge events since the CLI cursor. This is a "
            "diagnostic surface; use 'wait' for agent-facing play output."
        ),
    )
    p_poll.add_argument(
        "--wait",
        dest="wait_timeout",
        type=float,
        default=0,
        help="Block up to N seconds for new events",
    )
    p_poll.add_argument(
        "--all",
        action="store_true",
        help="Show all raw events (ignore cursor)",
    )
    p_poll.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Include scene/show/hide and metadata events",
    )

    p_act = sub.add_parser(
        "act",
        help="Pick a visible choice or screen button by number or label",
    )
    p_act.add_argument(
        "target",
        help=("Choice/button number, label, or choice ID. Numbers refer to the menu "
              "you last read; to make several choices in one shell line, use labels"),
    )
    p_act.add_argument("--by", choices=("auto", "number", "label"), default="auto",
                       help="Read the target as a displayed number only, a label only, or either (default)")
    p_act.add_argument(
        "--wait",
        action="store_true",
        default=True,
        help="Wait for next interaction after acting (default: on)",
    )
    p_act.add_argument(
        "--no-wait",
        action="store_false",
        dest="wait",
        help="Don't wait after acting",
    )
    p_act.add_argument(
        "--timeout", type=float, default=None,
        help="Action lifecycle timeout (up to 240 seconds with a 20-second story idle limit)"
    )
    # A reservation_busy refusal says "retry with the same action_nonce";
    # MCP act, CLI drag and CLI adjust already take one.
    p_act.add_argument("--action-nonce", help="Retry the same act occurrence")

    p_drag = sub.add_parser("drag", help="Drag a listed source onto a listed target")
    p_drag.add_argument("source", help="Source number, exact label or numbered row ID")
    p_drag.add_argument("--to", required=True, help="Target number, exact label or numbered row ID from the same state")
    p_drag.add_argument("--by", choices=("auto", "number", "label"), default="auto",
                        help="Read both endpoints as numbers only, labels only, or either (default)")
    p_drag.add_argument("--wait", action="store_true", default=True)
    p_drag.add_argument("--no-wait", action="store_false", dest="wait")
    p_drag.add_argument("--timeout", type=float, default=None,
                        help="Action lifecycle timeout (default: 60 seconds)")
    p_drag.add_argument("--action-nonce", help="Resume the same two-endpoint operation")

    p_adjust = sub.add_parser("adjust", help="Set an operable slider's adjustment position")
    p_adjust.add_argument("target", help="Slider number, label, or numbered row ID from state")
    p_adjust.add_argument("value", type=float, help="Finite adjustment position in the displayed units")
    p_adjust.add_argument("--by", choices=("auto", "number", "label"), default="auto",
                          help="Read the target as a displayed number only, a label only, or either (default)")
    p_adjust.add_argument("--wait", action="store_true", default=True,
                          help="Wait for the rebuilt slider readback (default: on)")
    p_adjust.add_argument("--no-wait", action="store_false", dest="wait")
    p_adjust.add_argument("--timeout", type=float, default=None,
                          help="Action lifecycle timeout (up to 240 seconds with a 20-second story idle limit)")
    p_adjust.add_argument("--action-nonce", help="Retry the same adjustment occurrence")

    sub.add_parser("choices", help="Show current choices")

    p_input = sub.add_parser("input", help="Provide text input")
    p_input.add_argument("text", nargs="+", help="Text to submit")
    p_input.add_argument(
        "--wait", action="store_true", help="Also wait for the next story interaction (input confirmation always waits)"
    )
    p_input.add_argument(
        "--timeout", type=float, default=None, help="Wait timeout (default: none)"
    )

    p_back = sub.add_parser("back", help="Close the current menu screen (Escape)")
    p_back.add_argument("--wait", action="store_true", help="Wait for next interaction")
    p_back.add_argument(
        "--timeout", type=float, default=None, help="Wait timeout (default: none)"
    )

    p_back_all = sub.add_parser(
        "back_all",
        help=(
            "Close overlay/menu screens until the story screen is back "
            "(bounded; a no-op when nothing is open)"
        ),
    )
    p_back_all.add_argument(
        "--wait", action="store_true", help="Wait for next interaction"
    )
    p_back_all.add_argument(
        "--timeout", type=float, default=None, help="Wait timeout (default: none)"
    )

    p_advance = sub.add_parser(
        "advance",
        help="Advance one dialogue interaction without auto-forward",
    )
    p_advance.add_argument("--wait", action="store_true", help="Wait for next interaction")
    p_advance.add_argument(
        "--timeout", type=float, default=None, help="Wait timeout (default: none)"
    )

    p_rewind = sub.add_parser(
        "rewind",
        help="Move one dialogue/checkpoint backward, or to the last choice",
    )
    p_rewind.add_argument("--to-choice", nargs="?", type=int, const=1, default=None, metavar="N",
                          help="Rewind to the last choice you made (N: that many choices back)")
    p_rewind.add_argument("--wait", action="store_true", help="Wait for next interaction")
    p_rewind.add_argument(
        "--timeout", type=float, default=None, help="Wait timeout (default: none)"
    )

    p_replay = sub.add_parser(
        "replay",
        help="Roll forward after rewind",
    )
    p_replay.add_argument("--wait", action="store_true", help="Wait for next interaction")
    p_replay.add_argument(
        "--timeout", type=float, default=None, help="Wait timeout (default: none)"
    )

    p_cmd = sub.add_parser(
        "cmd", help="Send a game command (next, auto_advance_on, etc.)"
    )
    p_cmd.add_argument(
        "command_name",
        metavar="name",
        help="Command name (next, rollback, auto_advance_on/off, skip_toggle, save, load, start, quit)",
    )
    p_cmd.add_argument(
        "command_args",
        nargs="*",
        metavar="key=value",
        help="Command arguments as key=value pairs",
    )
    p_cmd.add_argument("--command-nonce", help="Reconcile an unconfirmed command using its original nonce and identical arguments")
    p_cmd.add_argument("--wait", action="store_true", help="Wait for next interaction")
    p_cmd.add_argument(
        "--timeout", type=float, default=None, help="Wait timeout (default: none)"
    )

    p_recover = sub.add_parser("recover", help="Inspect suspended receipt delivery")
    p_recover.add_argument("--retry", action="store_true", help="Retry delivery of the original receipt; never replay a game action")

    p_set = sub.add_parser(
        "set", help="Get or set a runtime config value (e.g. auto_skip_single_choice)"
    )
    p_set.add_argument("key", nargs="?", default=None, help="Config key name")
    p_set.add_argument(
        "value", nargs="?", default=None, help="New value (omit to query current)"
    )
    p_set.add_argument(
        "--profile",
        "-p",
        default=None,
        help=("Apply a named profile from vnflight.json; the name \"default\" restores built-in values, "
              "keeping launch policy and visual settings"),
    )

    sub.add_parser("state", help="Show the current screen, its choices and the status line")

    p_info = sub.add_parser(
        "info",
        help="Show the game's status, stats, inventory and other information blocks",
        description=("Read-only game information the game shows outside the current screen. "
                     "`info` lists every block (large ones folded to a summary line); "
                     "`info INVENTORY` or `info STATS/Skills` shows one block in full. "
                     "Clicks nothing."))
    p_info.add_argument("node", nargs="?", metavar="NODE",
                        help="The block to show in full, as its header reads")

    p_sections = sub.add_parser(
        "sections",
        help="Show a screen section's rows, or set which sections replies fold",
        description=("Replies (act, wait, state, load, ...) may fold a long section into a "
                     "'--- NAME (closed) ---' header with an item count. `sections show NAME` lists "
                     "its rows and their numbers without clicking anything; `sections open NAME` and "
                     "`sections close NAME` set which sections later replies fold (open also lists "
                     "the rows)."),
    )
    p_sections.add_argument("action", choices=("show", "open", "close"),
                            help="show: list the rows now; open/close: replies show or fold them from now on")
    p_sections.add_argument("names", nargs="+", metavar="NAME",
                            help="Section name as its header reads, or its name without the hint in parentheses")

    p_saves = sub.add_parser("saves", help="List physical save slots and display names")
    p_saves.add_argument("--offset", type=int, default=0)
    p_saves.add_argument("--limit", type=int, default=50)

    p_save = sub.add_parser("save", help="Save the game to a save slot")
    p_save.add_argument(
        "slot", nargs="?", default=None,
        help="Save slot, e.g. 1-1; existing saves require --overwrite; not the bridge --slot. "
             "With no slot and no --name, writes the game's quick save, moving older quick saves down",
    )
    p_save.add_argument("--name", help="Optional name for the save")
    p_save.add_argument("--overwrite", action="store_true", help="Explicitly replace an existing save in this slot")
    p_save.add_argument("--other", action="store_true",
                        help="Allow replacing a save that is not yours (the player's or another vnflight slot's)")

    p_save_scan = sub.add_parser(
        "save-scan",
        help="Read-only scan for saves that may reference vnflight shim code",
    )
    p_save_scan.add_argument("path", help="Ren'Py .save file or directory to scan")
    p_save_scan.add_argument(
        "--recursive",
        "-r",
        action="store_true",
        help="Recurse into subdirectories when scanning a directory",
    )

    p_load = sub.add_parser("load", help="Load the game from a save slot")
    p_load.add_argument(
        "slot", nargs="?", default=None,
        help="Physical save slot, e.g. 1-1, not its display name or bridge --slot (default: the newest quick save, like the game's Quick Load; autosaves need their slot)",
    )
    p_load.add_argument("--name", help="Name used with save --name; cannot be combined with a slot")
    p_load.add_argument("--other", action="store_true",
                        help="Load a save that is not yours (the player's or another vnflight slot's)")
    p_load.add_argument("--wait", action="store_true", help="Wait for next interaction")
    p_load.add_argument(
        "--timeout", type=float, default=None, help="Wait timeout (default: none)"
    )

    p_history = sub.add_parser("history", help="Show recent transcript")
    p_history.add_argument("--last", type=int, default=None, help="Show last N events")
    p_history.add_argument(
        "--first", type=int, default=None, help="Show first N events"
    )
    p_history.add_argument("--all", action="store_true", help="Show all events")
    p_history.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Include scene/show/hide and metadata events",
    )
    p_history.add_argument(
        "--diag",
        action="store_true",
        help="With --json, also include raw transcript events as diag_events",
    )

    p_screenshot = sub.add_parser("screenshot", help="Capture a screenshot of the game")
    p_screenshot.add_argument("--no-marks", action="store_true", help="Leave the image unmarked")
    p_screenshot.add_argument(
        "--output",
        "-o",
        default="screenshot.png",
        help="Output filename (default: screenshot.png)",
    )

    p_reset = sub.add_parser("reset", help="Reset client state")
    p_reset.add_argument(
        "--bridge",
        dest="bridge_reset",
        action="store_true",
        help="Also reset the bridge server state",
    )

    sub.add_parser(
        "resync", help="Re-push active choice menu to the bridge (desync recovery)"
    )

    p_inspect = sub.add_parser(
        "inspect", help="Inspect game UI state (screens, focus, viewports)"
    )
    p_inspect.add_argument(
        "--focus", action="store_true", help="Show only the focus/clickable list"
    )
    p_inspect.add_argument(
        "--verify",
        action="store_true",
        help="Cross-reference scraped buttons vs focus list",
    )

    p_progress = sub.add_parser(
        "progress", help="Query game progress (story beats, choices, endings)"
    )
    p_progress.add_argument(
        "--graph",
        action="store_true",
        help="Show progress graph with visited/unvisited nodes",
    )

    p_mcp = sub.add_parser(
        "mcp", allow_abbrev=False, help="Start an MCP server for AI agents (Claude Desktop, Cursor, etc.)"
    )
    # Distinct dests from the global --bridge: argparse subparser
    # defaults would otherwise clobber a value parsed by the main parser
    # (``vnflight.py --bridge URL mcp`` must keep working).
    p_mcp.add_argument(
        "--bridge",
        dest="mcp_bridge",
        default=None,
        metavar="URL",
        help=(
            "Bridge server URL to connect this MCP session to "
            "(omit both bridge and session to start a private bridge)"
        ),
    )
    p_mcp.add_argument("--game", default=None, help="Game ID or slot to connect to")
    p_mcp.add_argument(
        "--slot",
        default=None,
        help="Specific bridge slot ID or game_id to bind this MCP session to",
    )
    p_mcp.add_argument(
        "--capabilities",
        default=None,
        help=(
            "Comma-separated MCP tool capabilities: play, lifecycle, "
            "diagnostic, admin, or all. Default: play"
        ),
    )
    p_mcp.add_argument(
        "--tools",
        default=None,
        help=(
            "Comma-separated exact MCP tool allowlist. Tools must also be "
            "enabled by --capabilities."
        ),
    )
    p_bridge = sub.add_parser(
        "bridge", help="Start the bridge server (standalone, blocks until stopped)"
    )
    p_bridge.add_argument("--host", default="127.0.0.1", help="Host to bind (default: 127.0.0.1)")
    p_bridge.add_argument("--port", type=int, default=8385, help="Port to bind (default: 8385)")
    p_bridge.add_argument("--quiet", action="store_true", default=argparse.SUPPRESS,
                         help="Suppress routine HTTP request logs; retain bridge diagnostics")
    # Accept the common global flags after the subcommand too.  `reset`
    # keeps its historical `--bridge` (= also reset the bridge server),
    # so it only gets the non-conflicting copies.
    for name, sub_parser in sub.choices.items():
        if name in _NO_COMMON_OVERRIDE_SUBCOMMANDS:
            continue
        _add_common_override_args(sub_parser, bridge=(name != "reset"))

    # Keep the exit-code contract set above under the verb list.
    parser.epilog = _format_command_groups(sub) + "\n\n" + parser.epilog
    for child in sub.choices.values():
        for option in ("session-file", "admin-token-file", "launcher-token-file", "slot-token-file"):
            child.add_argument("--" + option, default=argparse.SUPPRESS)
        child.add_argument("--admin-override", action="store_true", default=argparse.SUPPRESS)
    return parser

from .cli import VERSION
