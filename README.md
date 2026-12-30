# vnflight

<p align="center">
  <img src="docs/vnflight.png" alt="vnflight" width="220">
</p>

[![tests](https://github.com/vnflight/vnflight/actions/workflows/tests.yml/badge.svg)](https://github.com/vnflight/vnflight/actions/workflows/tests.yml)

**vnflight** is a shim that lets AI agents (and other clients) play Ren'Py games. The shim scrapes the text on the Ren'Py screen and sends it through a local bridge to a CLI or an MCP server, so an agent can read the story and make choices from text alone. Screenshots are available too, so agents with vision capabilities can look at the screen when text is not enough.

Let an AI agent play a visual novel, follow its decisions, or use it to help playtest your Ren'Py game.

The bridge runs locally by default. A connected AI client may send the story text and screenshots it receives to its model provider; that depends on the client and its configuration.

The game needs Ren'Py 6.99 or later with Python 2.7 or newer. Tested engines include 6.99.12 as bundled with DDLC, 7.x and 8.x. Adapters (the CLI flags call them mods) are executable Python compatibility code that runs inside the game; install only adapters you trust. They live in the separate [mods repository](https://github.com/vnflight/mods) (see [Adapters](docs/REFERENCE.md#adapters-mods)).

The project was developed mostly with the help of local and frontier AI models.

# Quick Install

Get vnflight in one of two layouts:

- Clone this repository. The commands below use `dist/vnflight.py`.
- Download `vnflight.rpy` and `vnflight.default.json` from the [latest release](https://github.com/vnflight/vnflight/releases/latest), plus one of the two builds: the standalone `vnflight.py` (a single file), or `vnflight-split.zip` (a faster-starting `vnflight.py` with its matching `_vnflight_runtime.py`; unzip both files, they only work together). Keep everything in one folder. For this layout, omit `dist/` or `dist\` from the commands below.

Requirements:

- Windows or Linux, and Python 3.10 or newer. See [platform limitations](KNOWN_ISSUES.md#platforms).
- On NixOS, the repository's Nix flake provides a `vnflight` command that also runs SDK games directly; see [NixOS](docs/REFERENCE.md#nixos) in the user guide.
- A locally installed Ren'Py game and a command that starts it. A built game (Steam, GOG, itch) starts from its own executable.
- For a game distributed as a Ren'Py project, such as the two sample games ([Mystic Cafe](https://github.com/vnflight/mystic_cafe), [Echoes of Tomorrow](https://github.com/vnflight/echoes_of_tomorrow)), a Ren'Py SDK from [renpy.org](https://www.renpy.org/latest.html); the game then starts as `<sdk>/renpy.exe <project dir>` (`renpy.sh` on Linux).
- For MCP mode only, the `mcp` package, 1.x (`python -m pip install "mcp>=1.26,<2"`, or `pip install -r requirements.txt` in a clone; tested with mcp 1.26 to 1.30). The CLI and the bridge need no third-party packages.

Open a terminal in the vnflight folder. If you already have `vnflight.json`, keep it and skip the copy.

**Windows (Command Prompt)**

Check that `py -3 --version` reports Python 3.10 or newer. Use `py -3` in
the commands below if `python` opens the [Microsoft Store](https://learn.microsoft.com/en-us/windows/dev-environment/python).
If the `py` launcher is missing but `python --version` reports a supported
version, use `python` instead.

```bat
py -3 --version
if not exist vnflight.json copy vnflight.default.json vnflight.json
```

**Linux**

Use `python3` for the Python commands in this guide. On Windows use `py -3` instead.

```bash
cp -n vnflight.default.json vnflight.json
```

Add your game under `games` in `vnflight.json`. Keep the other settings in the
file. For [Steam or GOG](#steam-and-gog), skip the SDK example below.

```json
{ "games": 
  { "my_game": 
    { "name": "My Visual Novel",
      "launch": "path/to/renpy-sdk/renpy.exe path/to/my_game"
    } 
  }
}
```

In Windows paths use `/` or `\\`; a single backslash is not valid JSON.

Quote each path that contains spaces inside the launch string. On Linux, also quote paths containing apostrophes (double quotes preserve an
apostrophe literally). Unquoted paths with spaces are separate arguments;
vnflight does not guess where one path ends and the next begins.

```json
"launch": "\"C:/Program Files/renpy-sdk/renpy.exe\" \"C:/Games/My Game\""
```

vnflight infers `handoff` for a standard SDK or direct executable launch. See [launch settings](docs/REFERENCE.md#additional-options) for wrappers and custom layouts.

## Steam and GOG

Use the store URL by itself for `launch`. Commands such as `steam -applaunch` and
`xdg-open steam://…` are refused. Set `always_on` for the first install so the
shim can register when the store starts the game.

On Linux use the native Linux build. Windows games running through Proton or Wine cannot register. For a library under `~/.local/share/Steam/steamapps/common/`, use the full installation path, for example `"game_dir": "/home/alex/.local/share/Steam/steamapps/common/My Game"`. Replace `alex` and the folder name. A literal `~` in this field does not expand.

The Steam app ID is the number after `/app/` in the store page URL, for
example `698780` for [Doki Doki Literature Club](https://store.steampowered.com/app/698780/).
You can also look in your library's `steamapps/` folder for the
`appmanifest_<id>.acf` file whose `installdir` matches the game folder under `common/`.
Use that number in `steam://rungameid/<id>`.

```json
{
  "games": {
    "ddlc": {
      "name": "Doki Doki Literature Club",
      "launch": "steam://rungameid/698780",
      "game_dir": "C:/Program Files (x86)/Steam/steamapps/common/Doki Doki Literature Club",
      "always_on": true,
      "handoff": "launch_file",
      "isolated_launch": "\"C:/Program Files (x86)/Steam/steamapps/common/Doki Doki Literature Club/DDLC.exe\""
    },
    "roadwarden": {
      "name": "Roadwarden",
      "launch": "goggalaxy://launchGame/1763268053",
      "always_on": true
    }
  }
}
```

Adjust both Windows paths for your library. `game_dir` points to the folder
**containing** `game/` and overrides automatic discovery. `isolated_launch`
is a command, so the path to the game's own executable needs the extra quotes
shown above if it contains spaces.

**Saves are shared by default.** For private Ren'Py saves and preferences with a
store URL, set `isolated_launch` to a working direct command and request
`--save-slot NAME` (MCP `save_slot`). Without that command, the slot only
identifies who owns saves in the shared folder. See [Installing the shim](docs/REFERENCE.md#installing-the-shim)
for the limits of isolation.

## Install the shim

Close the game. If you want [adapters](docs/REFERENCE.md#adapters-mods), first run
`py -3 dist\vnflight.py fetch-mods --output mods` on Windows or
`python3 dist/vnflight.py fetch-mods --output mods` on Linux, then set
`"mods_manifest": "mods/manifest.json"` at the top level of `vnflight.json`.

By default, the key under `games` must match the manifest ID. The bundled snapshot lists `echoes_of_tomorrow`, `echoes_of_tomorrow_r7`, `long_live_the_queen`, `mystic_cafe`, `roadwarden` and `slay_the_princess`. To keep your own key, set `"adapters": "roadwarden"` (or the matching ID) in that entry. Leave out `mods` to use the manifest. An explicit list overrides it, even an empty list.

Check that `games` lists your game and the intended adapter source. Use its key in place of `ddlc` or `my_game`
and check the target folder before confirming the install.

**Windows (Command Prompt)**

```bat
py -3 dist\vnflight.py games
py -3 dist\vnflight.py install-shim ddlc
```

**Linux**

```bash
python3 dist/vnflight.py games
python3 dist/vnflight.py install-shim my_game
```

If Steam opens but the game never registers, check for a prompt in Steam.
See [Troubleshooting](docs/REFERENCE.md#troubleshooting) before trying another launch.

Besides buttons and choices, agents can press screen keys, move sliders and
drag supported widgets; see [Keys, sliders and drags](docs/REFERENCE.md#keys-sliders-and-drags).

## MCP server

On Linux, use `python3` for the command in the example below. The same file is also an MCP server over stdio. Register it with your MCP client as a command; with the `lifecycle` capability the agent lists the configured games, launches the one it wants, plays it and stops it, all through tools:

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

### Delegating a session

For operator oversight, launch a game and delegate that reservation. Use an absolute path for the session file. The default data directory (`<data-dir>`) is `%LOCALAPPDATA%\vnflight` on Windows and `~/.local/share/vnflight` on Linux. If you set `VNFLIGHT_DATA_DIR`, use that directory in both commands and in your MCP client.

**Linux (Bash)**

```bash
session="${VNFLIGHT_DATA_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/vnflight}/sessions/agent.json"
python3 dist/vnflight.py launch my_game
python3 dist/vnflight.py delegate my_game --out-session-file "$session"
VNFLIGHT_SESSION_ENVELOPE="$session" python3 dist/vnflight.py mcp
```

**Windows (PowerShell)**

```powershell
$root = if ($env:VNFLIGHT_DATA_DIR) { $env:VNFLIGHT_DATA_DIR } else { "$env:LOCALAPPDATA\vnflight" }
$session = Join-Path $root 'sessions\agent.json'
py -3 dist\vnflight.py launch my_game
py -3 dist\vnflight.py delegate my_game --out-session-file $session
$env:VNFLIGHT_SESSION_ENVELOPE = $session
py -3 dist\vnflight.py mcp
```

Set `VNFLIGHT_SESSION_ENVELOPE` in the agent process's environment. A supplied `--session-file` must match that provisioned envelope; it cannot select another operator or agent's session. `delegate` never overwrites a session file: for the next launch, use a new `--out-session-file` or delete the old one once its agent has stopped.

Without `lifecycle`, the agent gets only playing tools. Delegation grants access to that reservation without handing over the operator's admin credential or local process-kill ownership. See the [user guide](docs/REFERENCE.md#mcp-server).

Neither client is required. The CLI and the MCP server are thin wrappers over the same tool handlers, so a custom integration can call those handlers from Python directly and render the results its own way (see [Building your own client](docs/DEVELOPER.md#building-your-own-client)).

# Supported games

Compatibility depends on the game and engine version. Image-only buttons or custom screens may need an adapter from the [mods repository](https://github.com/vnflight/mods). The following games and engine versions have been played through with vnflight:

| Game | Ren'Py | Adapter needed |
|---|---|---|
| Slay the Princess | 8.0 | No (optional, for choice pacing) |
| Doki Doki Literature Club | 6.99.12 | No |
| Roadwarden | 7.5 | Yes |
| Long Live the Queen | 8.5 | Yes |
| [Mystic Cafe](https://github.com/vnflight/mystic_cafe) | 8.5 | No |
| [Echoes of Tomorrow](https://github.com/vnflight/echoes_of_tomorrow) | 8.5 and 7.5 | Yes |

# Usage

```bash
python3 dist/vnflight.py launch my_game --wait     # starts the bridge and the game, waits for the menu
python3 dist/vnflight.py act Start                 # click a menu button by label
python3 dist/vnflight.py input "Mira"              # answer a text prompt, when the game asks for one
python3 dist/vnflight.py wait                      # read the story until a choice is needed
python3 dist/vnflight.py act 2                     # pick a choice by number (or by label)
python3 dist/vnflight.py state                     # footer, stats, inventory, visible buttons
python3 dist/vnflight.py stop my_game              # quit a game you launched
python3 dist/vnflight.py stop --bridge-only        # close your bridge once empty
```

`launch` (CLI and MCP) turns the game's auto-advance on, so `wait` reads on to the next choice. For line-by-line play, launch with `--no-auto`: the game's `default_profile` then decides, and with auto-advance off each line waits for `advance`.

An MCP client gets the same actions as tools once the server from [Quick Install](#mcp-server) is registered.

# What the agent sees

Example CLI flow on the sample game Mystic Cafe (`--wait` reads the story after native input confirmation):

```text
$ python3 dist/vnflight.py act Start
--- INPUT REQUIRED ---
What is your name? (default: Alex)

Answer with python3 dist/vnflight.py input "your text".

$ python3 dist/vnflight.py input "Mira" --wait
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

For a more in-depth guide, see [docs/USER.md](docs/USER.md) for your first session and [the reference](docs/REFERENCE.md) for all settings and [docs/DEVELOPER.md](docs/DEVELOPER.md) for developer notes.

# Related projects

[Neuro Ren'Py Implementation](https://github.com/caheuer/neuro-renpy-implementation) is a Ren'Py mod for the [Neuro Game API](https://github.com/VedalAI/neuro-sdk), where the game pushes dialogue to a streaming AI over a WebSocket and paces it with deadlines. vnflight is agent-driven instead: the client pulls the full screen state through a bridge and decides when to act, which is what CLI and MCP clients expect.

# License

MIT, see [LICENSE](LICENSE).
