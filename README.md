# vnflight

<p align="center">
  <img src="docs/vnflight.png" alt="vnflight" width="220">
</p>

[![tests](https://github.com/vnflight/vnflight/actions/workflows/tests.yml/badge.svg)](https://github.com/vnflight/vnflight/actions/workflows/tests.yml)

**vnflight** is a shim that lets AI agents (and other clients) play Ren'Py games. The shim scrapes the text on the Ren'Py screen and sends it through a local bridge to a CLI or an MCP server, so an agent can read the story and make choices from text alone. Screenshots are available too, so agents with vision capabilities can look at the screen when text is not enough.

Let an AI agent play a visual novel, follow its decisions, or use it to help playtest your Ren'Py game.

The bridge runs locally by default. A connected AI client may send the story text and screenshots it receives to its model provider; that depends on the client and its configuration.

The shim supports Ren'Py 7 and 8, plus Ren'Py 6.99.12 as bundled with DDLC (Python 2 and 3 engines). Adapters (the CLI flags call them mods) are executable Python compatibility code that runs inside the game; install only adapters you trust. They live in the separate [mods repository](https://github.com/vnflight/mods) (see [Adapters](docs/USER.md#adapters-mods)).

The project was developed mostly with the help of local and frontier AI models.

# Quick Install

Get vnflight in one of two layouts:

- Clone this repository. The commands below use `dist/vnflight.py`.
- Download `vnflight.rpy` and `vnflight.default.json` from the [latest release](https://github.com/vnflight/vnflight/releases/latest), plus one of the two builds: the standalone `vnflight.py` (a single file), or `vnflight-split.zip` (a faster-starting `vnflight.py` with its matching `_vnflight_runtime.py`; unzip both files, they only work together). Keep everything in one folder and run `python vnflight.py` wherever the commands below say `python dist/vnflight.py`.

Requirements:

- Python 3.10 or newer.
- A locally installed Ren'Py game and a command that starts it. A built game (Steam, GOG, itch) starts from its own executable.
- For a game distributed as a Ren'Py project, such as the two sample games ([Mystic Cafe](https://github.com/vnflight/mystic_cafe), [Echoes of Tomorrow](https://github.com/vnflight/echoes_of_tomorrow)), a Ren'Py SDK from [renpy.org](https://www.renpy.org/latest.html); the game then starts as `<sdk>/renpy.exe <project dir>` (`renpy.sh` on Linux and macOS).
- For MCP mode only, the `mcp` package, 1.x (`python -m pip install "mcp>=1.26,<2"`, or `pip install -r requirements.txt` in a clone; tested with mcp 1.26 to 1.30). The CLI and the bridge need no third-party packages.

```bash
cp vnflight.default.json vnflight.json      # then add your game under "games"
python dist/vnflight.py games                     # confirms the config is readable
python dist/vnflight.py fetch-mods --output mods  # optional: the tested adapter snapshot; then set "mods_manifest": "mods/manifest.json"
python dist/vnflight.py install-shim my_game      # after configuring adapters; copies vnflight.rpy (+ adapters) into <game>/game/
```

The examples below are entries for the `games` object of your copied `vnflight.json`, not whole files. A minimal entry:

```json
{ "games": 
  { "my_game": 
    { "name": "My Visual Novel",
      "launch": "path/to/renpy-sdk/renpy.exe path/to/my_game"
    } 
  }
}
```

Quote each path that contains spaces inside the launch string. On Linux and
macOS, also quote paths containing apostrophes (double quotes preserve an
apostrophe literally). Unquoted paths with spaces are separate arguments;
vnflight does not guess where one path ends and the next begins.

```json
"launch": "\"C:/Program Files/renpy-sdk/renpy.exe\" \"C:/Games/My Game\""
```

A game you own on Steam or GOG can be launched through its store URL. Launcher-started games need the always-on shim, because the launcher never passes vnflight's environment to the game:

Use a single complete URL for a store handoff. Launcher command lines such as
`steam -applaunch` or `xdg-open steam://…` are refused; use the URL itself or the
game's shipped executable.

```json
{ "games": 
  { "slay_the_princess": 
    { "name": "Slay the Princess",
      "launch": "steam://rungameid/1989270",
      "always_on": true
    },
    "roadwarden": 
    { "name": "Roadwarden",
      "launch": "goggalaxy://launchGame/1763268053",
      "always_on": true
    } 
  }
}
```

Launches are **not isolated by default**. Without MCP `save_slot` or CLI
`--save-slot`, the agent uses the player's existing save directory and persistent
data, including seen text, endings, achievements and preferences. Request a save
slot explicitly when you want separate agent progress.

For isolated agent sessions, configure `isolated_launch` with the game's own
shipped executable, quoting paths with spaces. These sessions support **one
agent per installed commercial game**, enforced across every CLI and MCP launch.
They run in place with private agent saves; they do not copy the game or sandbox
its code. Game scripts can change files in that installation, and the engine
can write logs, caches and compiled scripts there. **DDLC and other games that
create or delete their own game files require a separate operator-managed
installation for agent play.** Point `isolated_launch` at that installation's
shipped executable; private saves alone do not protect those files.
If startup could re-sign unsigned player saves inside the installation,
vnflight refuses before launch and leaves those saves untouched. Owned SDK
projects can use independent private test shells.

`dist/vnflight.py` and `dist/_vnflight_runtime.py` are a generated build of `src/vnflight/`: to change them, edit the source and run `python build_vnflight.py`. To generate one standalone Python file instead, use `python build_vnflight.py --single-file --output release/vnflight.py` (see [docs/DEVELOPER.md](docs/DEVELOPER.md)).

This release uses shim protocol 1 and adapter API 1. Upgrade the core/generated artifact and installed
shim together; an integration that allowlists agent tools must also expose `adjust` and
`drag`. After active runs finish, restart the affected operator-owned game, bridge,
MCP and integration processes so they load the matching installation. Adapter manifests
declare the minimum API they require; install the paired adapters with the shim.

State and wait responses also expose `input_controls`: observed screen key bindings,
bars and drag/drop widgets. A supported key binding also appears as a numbered
`Key i` row: use `act 3` in the CLI or `act(target="3")` through MCP, using the
number actually shown. Key rows follow the existing buttons and choices.

The key subset supports unmodified ASCII lowercase letters (`i` or `K_i`),
digits (`7` or `K_7`), semicolon (`;` or `K_SEMICOLON`), named keys such as
`K_RETURN`, `K_SPACE`, `K_ESCAPE`, arrows and function keys, and keymap names
such as `dismiss` or `game_menu` (through the first plain key the game's keymap
binds to them) when the rendered engine event tree proves the winning screen
binding. Engine keys below the screens (game menu, dismiss, rollback) do not
hide a screen binding, as for a player; skipping keys, which the engine reads
before any screen, do. It rechecks routing,
sensitivity and the selected binding before running the action in its screen's
scope. Supported actions are Return, Jump, Show, Hide, SetScreenVariable and
ToggleScreenVariable, including bounded lists of these. It sends no raw key event,
changes no focus, and cannot invoke engine-wide hotkeys through this path.
Unrelated SDK quick-menu buttons can remain alongside a key when their native
periodic callback is proven inert. This routing check never runs those buttons;
custom periodic callbacks and modified SDK callbacks keep the key discovery only.
Modifier chords, modifier keys, key releases, repeat bindings and other
punctuation remain discovery only; a key row does not emulate a physically held keyboard key.

Supported gameplay sliders appear after buttons and keys, with the operation
`adjust <number> <position>` (MCP: `adjust(target="3", value=60)`). Their rows
advertise `operations: ["adjust"]`; `act` cannot operate them. Positions run from
zero to the reported range, not necessarily in the game's units. Integer ranges
require whole-number positions. The engine applies clamping and step rounding;
the receipt distinguishes application from rebuilt, observed readback.

This limited slider path supports audited native store-field and screen-variable
providers. Preference, persistent and volume destinations are protected; arbitrary
object/dictionary targets and unknown providers remain read-only. Other keys,
unsupported bars and drag shapes remain **discovery only**, with `operations: []` and no
action numbers. Operable keys advertise `operations: ["act"]` and proven routing.
Supported drag pairs appear after sliders under DRAGS. Use `drag <source> --to <target>`
(MCP: `drag(source="4", target="5")`) only on rows advertising `drag_source`
and `drop_target`. Both controls must come from the same displayed state. Select
by number, unique exact label or numbered row `id` (`controls[].id`), not the
separate `control_id` or discovery `input_controls[].id`. A completed gesture
reports native observations, not game acceptance: target or position readback may
be unavailable, and callback observations may be truncated. Check their status
fields. `target_matched: false` means the completed gesture did not reach the requested drop target. Same-context restarts retain a gesture only while its exact native ownership and geometry remain valid. Cancellation can leave partial movement. A `wait` timeout only limits
observation; it does not cancel the gesture or prove that nothing happened.
Continue with `wait`: the CLI retains the pending nonce, and MCP accepts the
original `action_nonce`. Do not submit a new drag for an uncertain outcome.
Unsupported shapes remain discovery-only. Actions address native controls, without
coordinate addressing. Visual feedback moves the host pointer by default; set
`"move_host_pointer": false` in the game configuration to disable that movement.

The initial drag implementation is restricted to audited, unmodified Ren'Py
6.99.12.4.2187, 7.5.2.22081402 and 8.5.2.26010301 engine code. Both endpoints must
be live native `Drag` widgets in the same `DragGroup` and screen, with the default
single-widget join behavior and a full-widget drag handle. The group is limited
to 32 members. Audited passive Solid, Window, plain Text and Frame children are
supported; transformed endpoints, custom displayable classes, custom join
functions and off-screen dragging are not. The shim also checks surrounding
event handlers before permitting a gesture. A row can therefore remain read-only
even when its appearance resembles a supported control; its discovery reason
explains which evidence is unavailable. Engine updates require a new audit.

## MCP server

The same file is also an MCP server over stdio. Register it with your MCP client as a command; with the `lifecycle` capability the agent lists the configured games, launches the one it wants, plays it and stops it, all through tools:

```json
{ "mcpServers": 
  { "vnflight": 
    { "command": "python",
      "args": ["path/to/vnflight/dist/vnflight.py", "mcp", "--capabilities", "play,lifecycle"]
    } 
  }
}
```

With no bridge or session supplied, MCP owns a private local bridge that stays alive between games. It cleans up its owned games on exit. Default CLI commands target the operator's bridge, so they do not inspect or stop that private session.

For operator oversight, launch and delegate one game explicitly:

```bash
python dist/vnflight.py launch my_game
python dist/vnflight.py delegate my_game --out-session-file "<data-dir>/sessions/agent.json"
VNFLIGHT_SESSION_ENVELOPE="<data-dir>/sessions/agent.json" python dist/vnflight.py mcp
```

Set `VNFLIGHT_SESSION_ENVELOPE` in the agent process's environment (in PowerShell: `$env:VNFLIGHT_SESSION_ENVELOPE = "<data-dir>/sessions/agent.json"`). A supplied `--session-file` must match that provisioned envelope; it cannot select another operator or agent's session. `delegate` never overwrites a session file: for the next launch, use a new `--out-session-file` or delete the old one once its agent has stopped.

Without `lifecycle`, the agent gets only playing tools. Delegation grants access to that reservation without handing over the operator's admin credential or local process-kill ownership. See the [user guide](docs/USER.md#mcp-server).

Neither client is required. The CLI and the MCP server are thin wrappers over the same tool handlers, so a custom integration can call those handlers from Python directly and render the results its own way (see [Building your own client](docs/DEVELOPER.md#building-your-own-client)).

# Supported games

Compatibility depends on the game and engine version. Image-only buttons or custom screens may need an adapter from the [mods repository](https://github.com/vnflight/mods). The following games and engine versions have been played through with vnflight:

| Game | Ren'Py | Adapter needed |
|---|---|---|
| Slay the Princess | 8.0 | No |
| Doki Doki Literature Club | 6.99.12 | No |
| Roadwarden | 7.5 | Yes |
| Long Live the Queen | 8.5 | Yes |
| [Mystic Cafe](https://github.com/vnflight/mystic_cafe) | 8.5 | No |
| [Echoes of Tomorrow](https://github.com/vnflight/echoes_of_tomorrow) | 8.5 and 7.5 | Yes |

# Usage

```bash
python dist/vnflight.py launch my_game --wait     # starts the bridge and the game, waits for the menu
python dist/vnflight.py act Start                 # click a menu button by label
python dist/vnflight.py input "Mira"              # answer a text prompt, when the game asks for one
python dist/vnflight.py wait                      # read the story until a choice is needed
python dist/vnflight.py act 2                     # pick a choice by number (or by label)
python dist/vnflight.py state                     # footer, stats, inventory, visible buttons
python dist/vnflight.py stop my_game              # quit a game you launched
python dist/vnflight.py stop --bridge-only        # close your bridge once empty
```

`launch` (CLI and MCP) turns the game's auto-advance on, so `wait` reads on to the next choice. For line-by-line play, launch with `--no-auto`: the game's `default_profile` then decides, and with auto-advance off each line waits for `advance`.

An MCP client gets the same actions as tools once the server from [Quick Install](#mcp-server) is registered.

# What the agent sees

Example CLI flow on the sample game Mystic Cafe (`--wait` reads the story after native input confirmation):

```text
$ python dist/vnflight.py act Start
--- INPUT REQUIRED ---
What is your name? (default: Alex)

Answer with python dist/vnflight.py input "your text".

$ python dist/vnflight.py input "Mira" --wait
[Narrator] The city felt different tonight. A thick fog rolled through the narrow streets, muffling the sounds of traffic and turning the streetlights into pale ghosts.
[Mira] I really should have left the office earlier...
...
[Mira] I've walked this route a hundred times. How have I never noticed this place?
--- CHOICE REQUIRED ---
  | What do you do?
  1: Go inside — you could use a warm drink.
  2: Peer through the window first.
  3: Keep walking — it's late and you should get home.
---
```

Story lines carry the speaker in brackets, and `wait` reads until something needs an answer: a numbered choice like the one above (`act 1`), a text prompt (`input`), or a screen with real controls. It can also return on its timeout while the story is still arriving; the client then simply waits again. The quick menu (Back, Skip, Q.Save, Q.Load, ...) is chrome, not a decision, and never ends a wait.

# In-depth guide

For a more in-depth guide, see [docs/USER.md](docs/USER.md) for the user-facing features and [docs/DEVELOPER.md](docs/DEVELOPER.md) for developer notes.

# Related projects

[Neuro Ren'Py Implementation](https://github.com/caheuer/neuro-renpy-implementation) is a Ren'Py mod for the [Neuro Game API](https://github.com/VedalAI/neuro-sdk), where the game pushes dialogue to a streaming AI over a WebSocket and paces it with deadlines. vnflight is agent-driven instead: the client pulls the full screen state through a bridge and decides when to act, which is what CLI and MCP clients expect.

# License

MIT, see [LICENSE](LICENSE).

### Native interaction safety

An act belongs to the context in which its controls were published. Opening a
nested shop or dialogue suspends the parent menu; returning publishes that menu
again. A delayed choice whose menu no longer owns input refuses with
`menu_not_current` without selecting a value. Entering a child context confirms
navigation, not completion of the child's game logic.

Remote `start` accepts `start` and an adapter's local `vnf_player.start_labels`.
Other labels require the operator debug marker. Ordinary `advance` respects hard
pauses and `_dismiss_pause`; explicit pacing settings retain their documented
behaviour. Saves are refused during engine startup and splash screens.

Agent preference claims apply live. Persistent serialization uses a separate
snapshot with the player's values, preserving subsequent player edits. Removing
the shim after a killed session therefore does not leave those agent claims on
disk. Existing recovery stashes from earlier versions are still reconciled.

Changes to the shim or decision ownership need the unit tests and a live check
on both Ren'Py 7 and Ren'Py 8; see Testing in [the developer guide](docs/DEVELOPER.md#testing).
