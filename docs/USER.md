# Play a game with vnflight

Use this guide for a first session. The [reference](REFERENCE.md) covers configuration and troubleshooting. The [CLI command list](CLI.md) gives every flag.

You need Windows or Linux, Python 3.10 or newer and a game you own. The game itself needs Ren'Py 6.99 or later with Python 2.7 or newer. Check the engine version in its `log.txt`.

Commands assume a repository clone. Use `python3` on Linux or `py -3` on Windows in place of `python`. In a release folder use `vnflight.py` instead of `dist/vnflight.py`. Keep `_vnflight_runtime.py` beside the launcher if you have the split build. The standalone build needs only the script, shim and configuration files.

## The config file

Copy `vnflight.default.json` to `vnflight.json` in the project root. Add an entry under `games`, keeping the supplied timing profiles. Here is a minimal file for a local project.

```json
{
  "games": {
    "my_game": {
      "name": "My Visual Novel",
      "launch": "C:/RenPy/renpy.exe C:/Games/my_game"
    }
  }
}
```

In Windows paths use `/` or `\\`; a single backslash is not valid JSON.

Replace the paths with your SDK and project paths. A packaged game can use its own executable. For a store launch follow the [Steam and GOG instructions](../README.md#steam-and-gog). See [all settings](REFERENCE.md#the-config-file) or the [NixOS setup](REFERENCE.md#nixos).

## Installing the shim

Close the game. Check that the first command lists your game ID and the expected adapters, then install the shim.

```sh
python dist/vnflight.py games
python dist/vnflight.py install-shim my_game
```

For Steam or GOG Galaxy use `install-shim my_game --always-on`. Reinstall whenever you update the shim or its [adapters](REFERENCE.md#adapters-mods).

## Launch

**Ordinary play shares your saves and preferences.** Back them up first. For a direct launch with private saves, use a named namespace.

```sh
python dist/vnflight.py launch my_game --save-slot practice --wait
```

A store URL needs a direct `isolated_launch` command for isolation. Without it the slot only identifies your saves in the shared folder. See [save storage](REFERENCE.md#saves).

## Play

Read the reply before choosing. Use the number shown beside the action you want. These are examples to run as needed.

```sh
python dist/vnflight.py act 1
python dist/vnflight.py wait
python dist/vnflight.py state
```

- `act` selects a displayed choice or button and reads on.
- `wait` reads more story when the game is still moving. It resumes playback after a rewind.
- `state` shows the current controls without resuming playback. If an action is unconfirmed, check its outcome before trying again.
- `input "Mira" --wait` answers a text prompt and reads on.
- `screenshot` marks the controls. Use `--no-marks` for a clean image.

For details see [reading replies](REFERENCE.md#cli) and [input confirmation](REFERENCE.md#cli-outcomes-and-input-confirmation).

## MCP server

To play through an AI client instead, stop your CLI game first with `python dist/vnflight.py stop my_game`. Register this command in the client's MCP settings. Use an absolute script path and a Python command available to that client.

```json
{
  "mcpServers": {
    "vnflight": {
      "command": "python",
      "args": ["C:/vnflight/dist/vnflight.py", "mcp", "--capabilities", "play,lifecycle"]
    }
  }
}
```

The client can now list and launch games on its own private bridge. A new launch there stops its previous game and loses unsaved progress. Your AI client may send story text and screenshots to its provider. See [MCP and delegation](REFERENCE.md#mcp-server).

## Saves

In a CLI session, save with `save --name camp`, list saves with `saves` and return with `load --name camp`. In MCP use `save(name="camp")`, `saves()` and `load(name="camp")`. Reuse the same private namespace on later launches. A bare save rotates quick saves. Check the destination before allowing an overwrite.

## Removal

Stop the game with `python dist/vnflight.py stop my_game` or the MCP `stop` tool. Back up saves, including any under `game/saves`. Check [save compatibility](REFERENCE.md#save-compatibility) before removing scripts. Follow the [removal checklist](REFERENCE.md#removing-the-shim-and-adapters) for the shim, compiled files, adapters and receipt. Keep your saves and persistent data.
