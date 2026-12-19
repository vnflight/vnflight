# User guide

Everything runs from `vnflight.py`: `dist/vnflight.py` in a clone of the repository, or `vnflight.py` in a flat release folder. The faster split build requires `_vnflight_runtime.py` beside it, from the same build; the standalone build needs no runtime companion. Both also ship `vnflight.rpy` and `vnflight.default.json`. It reads `vnflight.json` from the project root (the clone root, or the flat folder) to find games and timing profiles, and it starts the bridge for you when you launch a game. This guide covers the config file, installing the shim, the CLI essentials (the full verb list is in [CLI.md](CLI.md)), the MCP server, profiles, adapters, save compatibility, removal, and troubleshooting.

## Engine requirements

The shim requires Ren'Py 6.99 or later with Python 2.7 or later **in the game**. Check the version near the top of the game's `log.txt`. Installing a newer Python on your computer does not change the interpreter the game uses.

## The config file

Copy `vnflight.default.json` to `vnflight.json`. A game needs a name and the command that starts it; that is enough to play:

```json
{ "games":
  { "my_game":
    { "name": "My Visual Novel",
      "launch": "path/to/renpy-sdk/renpy.exe path/to/my_game",
      "handoff": "environment"
    }
  }
}
```

The file also carries the timing `profiles` and, at the top level, the adapter keys below.

Unknown top-level or game-entry fields and incorrect core value types are refused
with the file and field name. Prefix notes with `_`; game/profile entries whose
names start with `_` remain disabled examples. Profile settings are checked by
the runtime, including adapter-defined settings and supported value conversion.
For configs shared with companion tools, core accepts the top-level `bridge_script`
and per-game `overlay`, `default_hints`, `hint_sets`, `journal`, `journal_scope` and
`rewind` fields without using them; those tools own their meaning and validation.

### Additional options

- `"handoff": "environment"` or `"launch_file"`\
  Declares how launch identity reaches the game. Use `environment` for a directly
  launched game executable or SDK; use `launch_file` for a single store URL.
  CLI and MCP launchers share this decision. Without the field, vnflight
  recognizes a single URL or a supported runtime beside a `game` or `renpy`
  directory: `.exe` or `.py`, plus `.sh` or an executable with no extension on
  Linux and macOS. Batch files and shortcuts are never inferred.
  Other command shapes are refused rather than guessed from a list of launcher
  names. Declare `environment` only for a directly owned child, not Steam, shell,
  or other intermediary launchers. `isolated_launch` must pass the same native
  executable check; its name alone does not authorize an environment handoff.
  macOS `.app/Contents/MacOS/...` executables, inner `lib/py3-...` executables,
  and custom runtime layouts need a declared `environment` handoff.
  `handoff` applies only to `launch`; set `isolated_handoff` separately for an
  `isolated_launch` with a custom layout. Private slots always require an
  existing executable and environment handoff; recognizable protocol URLs in their
  arguments are refused, including with an explicit handoff. An explicit custom
  `environment` declaration vouches for the command's behavior: a script must
  launch the game with the supplied environment, without handing it to Steam,
  GOG or another existing launcher. The declaration also covers opaque or encoded
  arguments whose meaning vnflight cannot determine. The URL check catches
  recognizable forms; it does not inspect scripts or prove custom commands safe.
  Relative executables resolve against
  the configuration directory; game arguments do not select the handoff.
  The executable must exist before anything starts or stops: a path must name a
  file, and a bare program name with an `environment` handoff must be on `PATH`.
  The launch then runs the file found there. A Python script runs only when
  named by its path, never when found on `PATH` (as `PATHEXT` can do on Windows).
  On Windows the file must be a `.bat` or `.cmd` file, a named Python script, or
  a program Windows can start (a 32- or 64-bit executable, whatever its suffix);
  anything else, such as a `.vbs` script or a file merely named `.exe`, is refused.

- `"launch"`\
  One of: a Ren'Py SDK plus a project directory (`renpy.exe path/to/game`; `renpy.sh` on Linux and macOS), a game executable, `steam://rungameid/<appid>`, or `goggalaxy://launchGame/<id>`. Relative paths are relative to `vnflight.json`; for the two store forms the id in the URL is how vnflight finds the installed game and its process.
- `"game_dir": "path/to/installed/game"`\
  Overrides automatic store discovery. Point to the installed folder containing `game/`. See the [Windows Steam example](../README.md#steam-and-gog) for both paths.
- `"always_on": true`\
  Default to an always-on shim on first installation; needed for Steam, GOG Galaxy and other launcher-started games, which never see vnflight's environment. Once installed, the receipt preserves that installation's activation choice. Change it with `install-shim --always-on` or `--no-always-on`; editing the config alone does not change an existing installation. The older `"install_shim_flags": ["--always-on"]` still works.
  Launch and install booleans use JSON `true` or `false`, without quotes. Invalid types are refused with the configuration path and field name before installation or launch. `install_shim_flags` accepts only `--always-on` and `--no-mods`; pass other installer options on the command line.
- `"default_profile": "turbo"`\
  A timing profile applied right after launch (see Timing profiles).
- `"strict_action_bindings": true`\
  Require supported binding evidence for the selected action; default false permits structurally selected unproven actions and marks their execution `binding_validation: "unverified"`. Known target/value changes always refuse. Set this in the game entry or its `default_profile` (game overrides profile). It is read at launch; remote playback settings cannot downgrade it.
- `"move_host_pointer": false`\
  Disable host-pointer movement used for action feedback and highlighting. The default is true. Actions still address native game controls when pointer movement is disabled. For launches without this setting, the operator may also set `VNFLIGHT_MOVE_HOST_POINTER=0`.
- `"briefing": "path/to/briefing.md"` or `"briefing_text": "..."`\
  Spoiler-free text shown by `briefing <game>` and included in `prompt <game>`.
  A briefing file must be UTF-8; one that cannot be read is reported on its own game
  (`games`, `briefing`) and does not affect other games.
- `"external_links": "return" | "open"`\
  Operator launch policy, default `"return"`. Agent actions return external URLs without opening them. A native action list containing `OpenURL` or `Function(webbrowser.open, url)` (including `open_new` and `open_new_tab`) returns the URLs before running any of its actions. Set `"open"` explicitly in the game's configuration (or its launch profile) to allow native URL opening. Agents cannot change this policy through playback settings. Player clicks retain the game's behavior. If a custom callback reaches the URL opener after earlier effects, vnflight reports the URL and that those effects may have run, even if the callback catches the refusal. The same policy covers agent drag, hover cleanup, and input callbacks. A blocked Enter action can leave text in the field. Read state before answering again.

  Masked fields can supply text to nearby controls. While a masked form is visible, button descriptions omit action arguments. On the masked form itself, vnflight also skips tooltips and accessibility descriptions that could disclose field values. Text the game displays openly remains visible. Blocked links from masked input and form buttons appear as `[masked]`. A masked button's error message can also be withheld. If a click also releases a previous private hover, all URLs in the combined receipt stay hidden.
- `"mods": [ { "source": "path/to/adapter.rpy", "target": "vnf_name.rpy" } ]`\
  An explicit adapter list, which wins over the manifest; an empty list means no adapters. Leave the key out to take the adapters from the manifest entry for the game id (`"adapters": "<other id>"` reuses another entry's).
- `"debug": true` / `"debug_logs": "logs/my_game"`\
  Turn on the shim's command/action log and choose its directory. Logging is off by default; `launch --debug` / `--no-debug` override per launch. A configured relative directory is resolved against `vnflight.json` (or `--games-dir`), and an absolute directory is used directly. Without `debug_logs`, the log is in the installation root. Private launches use their recorded private log directory. When running the shim directly without vnflight's launcher, a relative `VNFLIGHT_DEBUG_LOGS` environment value is resolved against the game's installation root. The log uses `vnflight_debug_current.log` and one bounded `.1` backup across launches.
- `"mods_manifest": "path/to/mods/manifest.json"` (top level)\
  The adapter manifest games take their adapters from; see Adapters.
- `"mods_snapshot": { "url": ..., "sha256": ... }` (top level)\
  The pinned snapshot `fetch-mods` downloads when run without arguments; see Adapters.

## Installing the shim

```bash
python dist/vnflight.py install-shim my_game              # shim + the game's adapters
python dist/vnflight.py install-shim my_game --always-on  # for Steam/GOG/launcher games
python dist/vnflight.py install-shim my_game --no-mods    # core shim only
```

This copies `vnflight.rpy` (and each configured adapter, under a `vnf_*.rpy` name) into the game's `game/` directory. It asks for confirmation; the global `--yes` (before the verb: `python dist/vnflight.py --yes install-shim my_game`) skips the prompt. A target without a `game/` directory is refused, since that almost always means the path in `vnflight.json` is wrong; `--create-game-dir` overrides that for a game laid out differently. Relative paths in a game's `launch` are resolved against `vnflight.json`, never against the directory you run the command from. `install-shim` always prints text, even with `--json`.

Close the game before installation. The installer prepares the new scripts before
replacing files and rolls back completed replacements/removals if an ordinary
file operation fails. If rollback is also blocked, it reports the affected paths
and retains backups. This is not a crash-atomic update of the entire directory;
after an interrupted install, rerun installation before launching the game.

The installer records activation and adapter management in `game/.vnflight-install.json`,
alongside a hash of the installed shim. The receipt preserves an explicit
`--no-always-on` even when the config defaults to always-on. A plain reinstall
preserves that activation choice. `--no-mods` also skips adapter checks at launch;
it leaves existing adapters in place. Reinstall without that flag to resume
managing and checking the configured adapters. The receipt never permits an old
shim version; reinstall after updating core or repairing an interrupted install.

The `vnf_*.rpy` names in that directory are reserved for installed adapters.
Reinstalling removes adapters no longer in the selected configuration, including
their `.rpyc` files and compiled-only leftovers. The confirmation lists removals;
`--no-mods` skips adapter changes, as does installing by an unresolved game path.
When a game configuration is resolved, obsolete adapters are moved out of the
`game/` directory into a reported `.vnflight-adapter-backup-*` directory alongside
it. Status checks report obsolete adapters as stale. Keep unrelated game scripts
outside this reserved filename prefix.

On Windows, try a normal terminal first. The installer needs write access to this game's `game/` folder.

The installed shim is inert during normal play. It activates only when the game is started with `VNFLIGHT_ENABLED=1` in its environment, which `vnflight.py launch` sets for games it starts directly, or when it was installed with `--always-on`, which patches the copy to be active unconditionally. Use `--always-on` for games that Steam, GOG Galaxy or another launcher starts, since those never see the launcher's environment.

Reinstalling preserves the installed activation choice unless specified explicitly. `install-shim my_game --no-always-on` restores environment-controlled activation, overriding an `always_on` config default for that installation.

Store launches require a matching installation receipt with always-on activation.
vnflight refuses a disabled or unverified store handoff before reserving a slot or
starting the game, with the required `install-shim my_game --always-on` command.
Direct executable and SDK launches can retain environment-controlled activation.

Direct executable and SDK launches receive their identity through the environment and write no handshake file. Ordinary store launches use `game/vnflight_launch.json` for the bridge address, configured game id and separate shim credential; the store opener receives no `VNFLIGHT_*` variables. The bridge must already hold the matching reservation: starting an always-on game directly from its executable or store cannot register it. With no session credential, the shim disables itself without contacting the bridge. Start it through vnflight; live adoption is not supported. An explicit environment identity takes precedence over a different launch file. Unclaimed files expire after 15 minutes; a claim remains bound to its captured process identity. `stop` removes the launch file it owns.

**Shared saves are the default.** Without CLI `--save-slot` or MCP `save_slot`,
the game uses the player's saves and persistent data, including seen text,
endings, achievements and preferences. Ren'Py may also write copies to
`game/saves/` inside the installation. Where enabled, [Steam Cloud](https://help.steampowered.com/en/faqs/view/68D2-35AB-09A9-7678)
can sync game data across devices.

For a Steam or GOG URL, set `isolated_launch` to a command that starts the
game's own executable directly, for example `"\"C:/Games/Example/Example.exe\""`.
Ordinary launches still use the store. A store client cannot reliably pass the
isolation settings to the game. Without `isolated_launch`, **saves stay shared**.
The slot name only identifies which saves belong to that vnflight slot.

With a direct launch, `--save-slot NAME` isolates both saves and persistent data, including preferences, in that namespace. The game's Load screen and QuickLoad see only that namespace's saves. A save location the game adds itself (a store build's own cloud folder, for example) is left out of the run: the game's Save and Load screens, Quick Save, autosave and vnflight's tools then use only the private folder, also when the game adds its location later, changes its save directory or installs a save store of its own, and the first read names each location left out. Saves written in an isolated run still record their vnflight slot, so one that ever reaches a shared folder is never taken for the player's. A fresh namespace starts with default preferences, including window mode and volume. Relaunch cleans up only an owned reservation recorded in the selected session. A delegated session cannot force-replace another session's process. The shared cursor file is never proof of process ownership.

Isolated launches also set `RENPY_MULTIPERSISTENT` before the engine starts. This does not change engine versions or rename existing saves. New isolated slots keep saves, persistent and MultiPersistent under a private container outside the player's Ren'Py folder. Owned SDK projects use private project copies, excluding player saves. Commercial games run in place with one agent per install, a private primary savedir and shim slot isolation. The unsigned-save guard runs before launch. Game scripts can still write to their installation; use a separate install for games that change their own files. Packaged isolation requires a verified current shim. Ordinary launches keep their original storage; existing saves are never moved. An older checkpoint without recorded storage roots is refused rather than redirected.

All vnflight launchers, including checkpoint restore, share an installation claim for packaged games. A second launch is refused until the owner stops it. SDK project copies may run concurrently with separate writable namespaces and receive credentials through their environment without writing a shared handshake. Sessions and checkpoints record the actual storage roots for inspection and retention. The claim store coordinates launchers running as the same OS user; it is not exclusion against other OS users or manual launches. The old `multi_instance` configuration flag does not override the plan's isolation decision.

Operators can inspect claims without a live bridge using `claims`, and release a proven-dead owner with `claims --release CLAIM_ID`. Prepared claims record the creator's process identity; spawning claims also check for an unregistered native child. A previous-boot claim is reclaimable. `--abandon-unverified` is an explicit operator assertion that an unidentifiable older launch has stopped; known-live owners still refuse.

vnflight adopts the game process that registers, not a process found by its folder. Each launch hands the game its own launch ID and shim secret (through the environment, or the launch file for a store launch). The bridge accepts a registration only with that launch's secret, and only when the operating system reports that the process ID the shim names is the process holding the registering connection; it then records that process's identity. A game started through a wrapper anywhere on disk (a shell script, a batch file) is therefore adopted, and parallel launches each adopt their own game. A direct or SDK launch keeps its secret in the game's environment, so a copy started by hand cannot register. A store launch adopts whichever process of that install claims the launch file first, normally the game the store starts. Later stops compare the recorded process start time, so a reused PID is never signalled.

The connection check is supported on Windows and Linux. When the bridge cannot determine the connection's owner, or the owner is not the process the shim names, registration is refused with `registration_process_unverified` and its reason. A compatibility layer or sandbox whose game reports a process ID other than its host process ID (Wine or Proton under Linux, a separate PID namespace) is refused in this way. A refusal saying the bridge did not verify the registered process means the bridge is older than the launcher: restart it with the same vnflight version.

Recovery scopes only answer whether a crashed launch left a game running. Recovery checks the launched project or script argument, so an unrelated CLI using the same Python does not hold the installation. Older claims without these scopes remain unverified; inspect the stopped launch before using `--abandon-unverified`.

On Linux, stopping an unregistered launch pauses the verified launcher before listing its children when the kernel supports process file descriptors. This can add about two seconds to a forced stop. If the launcher has already exited or cannot be paused, a new engine can escape that check. If cleanup is unconfirmed, check whether the game is still running, close it if necessary and retry `stop`. Use `--abandon-unverified` only after verifying the game has stopped.

macOS is unsupported. vnflight cannot track a launcher’s child processes there, so closing the launcher may leave a game running.

On Linux, an inaccessible process owned by the launch's user and started after its creator keeps an unregistered claim's liveness `unknown`. Non-dumpable services such as a newly started `ssh-agent` can cause this conservative refusal. Inspect the claim before using the operator's abandon option; an unknown process is never treated as dead automatically.

Storage is retained by default, including checkpoints. `claims --remove-storage PRIVATE_ROOT` permanently removes an explicitly named, recorded private container after verifying that it is unclaimed. It never accepts an ordinary player save directory. The store uses one persistent registry lock; lock inodes are not deleted while other processes may be waiting on them.

Reinstall after every update of `vnflight.rpy` or an adapter, then restart the game. `launch` refuses a game whose installed shim no longer matches the source, and says so. The installer refreshes the compiled shim and adapter files when their sources change. Keep the game's own `.rpyc` compiled scripts; existing saves can depend on their statement identities. The installer clears regenerable `.rpyb` bytecode and analysis caches so Ren'Py can rebuild them. It clears these compiled files before replacing anything: if one cannot be removed (on Windows, usually because the game is still running), nothing is installed; close the game and run `install-shim` again.

This release uses shim protocol 1 and adapter API 1. Upgrade the core/generated artifact and installed
shim together; an integration that allowlists agent tools must also expose `adjust`,
`drag`, `sections` and `info`. After active runs finish, restart the affected operator-owned game, bridge,
MCP and integration processes so they load the matching installation. Adapter manifests
declare the minimum API they require; install the paired adapters with the shim.

## CLI

`python dist/vnflight.py <verb> [options]`. Global options go before the verb: `--json` for structured output (`--debug-json` for the full envelope), `--slot <slot-or-game_id>` when more than one game is running, `--bridge <url>` (default `http://127.0.0.1:8385`), `--quiet`, `--yes`.

The verbs you need to play a game:

| Verb | What it does |
|---|---|
| `launch <game>` | Start the bridge and the game; `--wait` waits for the first menu |
| `wait` | Read the story until a choice or text input is needed |
| `act <target>` | Pick a choice or a screen button by number, label or id; waits for the next interaction |
| `input <text>` | Answer a text prompt |
| `state` | The current screen, its choices and the game's one-line status |
| `info [NODE]` | The game's stats, inventory and other information blocks; one block with NODE |
| `screenshot` | Capture the game window with controls marked, or use `screenshot(marks=false)` for a clean image |
| `save [slot]` / `load [slot]` | Save and load; `save` with no slot and no `--name` is the game's quick save (`quick-1`, older quick saves move down as with the game's Quick Save), and `load` with no slot loads the newest quick save (autosaves need their slot; named saves can use `load --name NAME`) |
| `stop <game or slot>` | Stop one game you launched; `stop --bridge-only` closes an empty bridge |

The play loop is `wait`, read, `act`, repeat; when the game asks for text, `input` answers it. `act` accepts what `wait` and `state` showed you: a choice number, a choice label, or a screen button label. When a panel covers the story (a kit, a log, a map), `state` lists the panel's own buttons; `back` closes one panel, `back_all` closes them all.

Numeric acts refer to the last numbered controls returned to you. When a control's label is itself a number (a menu "5 / 3 / 1"), a bare digit that matches another row's label is refused as ambiguous; say which you mean with `act 2 --by number` (displayed number 2) or `act 5 --by label` (the row labelled "5"). MCP takes the same `by="number"|"label"` argument; `drag` accepts it for both endpoints. Internal reads during saving or inspection cannot update that binding. If no such response is recorded (including an older CLI checkpoint), read `state` before choosing a number. Reusing an act nonce with different arguments is refused. A refused act may include fresh story or a new menu, but still reports failure: that output does not prove your requested action ran.

Unnumbered compact controls are selected by label or ID. Exact labels take precedence over prefix matches across both choices and buttons, and prefixes over a match that starts at a later word of the label (`Foggy Lake` finds `[map: Foggy Lake ...]`); a match never begins inside a word (letters and digits form words; spaces, punctuation, apostrophes and hyphens split them), so `Rest` does not select a line ending in "forest". Ambiguous matches refuse. JSON state/wait responses include the numbered `controls` table. `choices` and Back return and remember the same projection.

Text output removes terminal escape sequences from game text, keeps control labels on one line, and prefixes continuation lines and game text resembling vnflight headers with `  | `. This separates game content from numbered controls and tool guidance. Structured JSON retains the original text and control identities; these display protections do not change what an action targets.

Buttons may also show the game's accessibility description and tooltip, for example `empty slot — Save slot 3: empty slot`. The visible label and number stay the same. You can use a unique description as an `act` target; ambiguous descriptions refuse. The shim reads tooltip metadata without hovering or running hover actions. An unlabelled icon uses author text when available. JSON controls preserve `description`, `tooltip`, and an enclosing `group_description` separately.

Without visible or author-supplied text, a bar or drag takes the label a player
reads next to it in its own row, column or box: `Music` for a bar beside or under
the text `Music`, each skill name in a grid of skill/bar pairs. A header above
several controls, text after or on both sides of a control, a text placed freely
on the screen, text with a digit (it reads out a value) or a paragraph names
nothing. Buttons and hotspots are never named from text beside them: that text is
as often a heading (a panel title next to its close icon) as the icon's name, so a
game adapter names a game's icons. An unnamed control keeps a neutral label such
as `[unlabelled]` (an unnamed bar is left out of the bar values line); select it
by its displayed number. To opt into labels guessed
from action values, Jump targets or image filenames, use
`set infer_control_labels true` or add `"infer_control_labels": true` to a
profile. It defaults to `false`. Guessed names may expose internal identifiers
and need not describe the control accurately; a label from the layout takes
precedence over them. Adapters can still supply explicit labels. After changing this setting, read `state` again before selecting a control.

When a button has a right-click action, it appears as a separate numbered control, such as `Item (right click)`. Select that row with `act` to run the alternate action. The ordinary `Item` row still performs a left-click. Both routes are checked against the current widget and any covering modal before execution.

Visible text hyperlinks also appear as controls, using the linked words as their
label. Their annotation distinguishes a popup, a story change, a game-defined
action or an external URL. Links on dialogue screens remain discoverable with
screen scraping disabled. A changed target, covered link or disabled link cannot
be clicked. In-game links run the text style's native callback; external links
follow the operator's `external_links` policy (return the URL by default).
Automatic dialogue pacing holds a line containing a visible usable link. Use
`act` to follow it, or `advance` to continue reading without following a link.
Links in permanent HUD screens do not hold unrelated dialogue.

A numbered `act` is checked against what the agent was shown
(`VNFLIGHT_ACT_SAMENESS=seen`, the default). It runs when all of these hold:

- The game identity is unchanged: timeline, menu request and interaction
  owner.
- The chosen row's recorded binding is unchanged, and a button is the same
  occurrence: one that disappeared and came back is not followed.
- Nothing now blocks the row.

Changes the agent never saw, such as a fading pop-up's buttons, do not refuse
it. If the printed list changed and the chosen control moved, `act` follows
that control to its current number and never reinterprets the old one. If the
control is gone, the refusal says "that choice is no longer on screen".

A control is never followed if story the agent has not read arrived in the
meantime, or if its binding cannot be proven. `VNFLIGHT_ACT_SAMENESS=raw`
restores the strict check, which refuses on any change to the published
controls.

Game text reaches the agent as the game wrote it, with terminal control
codes removed and each label on one row. For games you do not trust,
`VNFLIGHT_GAME_TEXT_GUARD=1` also quotes game lines and speaker names that
look like vnflight's own output (a `--- CHOICE REQUIRED ---` header, a
numbered row, `[user]`), so a game cannot pose as a menu or a tool message.

Some games show the last line again as the menu's caption. At a choice the
agent sees it once: the last line is dropped when it repeats one of the two
lines before it (`VNFLIGHT_DEDUPE_MENU_CAPTION=0` turns this off). Some games
also have the player character speak the option just picked; that line is kept
by default, because it confirms the choice registered.
`VNFLIGHT_DEDUPE_SPOKEN_CHOICE=1` drops the first story line after
"Selected N: …" (or "Clicked …") when it says the same as the option; text
alone cannot tell who speaks, so another character repeating the phrase word
for word would be dropped too. Only repeats of a real phrase count (not "No."
or "..."), and only the text the agent reads changes; JSON, transcripts and act
matching keep every line. `VNFLIGHT_DEDUPE_ECHOES=0` turns both rules off.

An `act` that is refused before anything ran is retried once automatically.
This covers two refusals: "the displayed choices changed", which happens
before submission, and a refused receipt that confirms nothing executed. The
retry is a complete new attempt with every usual check. It runs only from the
original act, within that act's time limit, and only when no story arrived in
between. If the menu really changed, the retry is refused too and the agent
sees that refusal. A successful retry is silent in text. JSON always records
each attempt in `attempts`, with `retry` set to `succeeded`, `pending` (still
settling), `refused`, `failed` (it ran and failed), `unconfirmed` or
`skipped`. The retry only runs when the complete control table, in order,
still matches the one shown, and the chosen row is unchanged. A later `wait(action_nonce=...)` for a replaced
attempt names the attempt that replaced it. Settings (environment variables
for the CLI and MCP server):

| variable | default | effect |
|---|---|---|
| `VNFLIGHT_ACT_AUTO_RETRY` | on | `0` turns automatic retries off |
| `VNFLIGHT_ACT_AUTO_RETRY_LIMIT` | `1` | retries per act (at most 2) |
| `VNFLIGHT_ACT_RETRY_NOTES` | off | `1` shows "(auto-retry ...)" notes in text |

The `timed_choices` setting decides which game timers wait for the agent.
The default, `auto`, holds only a timer whose action can end the current menu,
called screen or input decision (a Jump, Call or Return, also in either branch of
an `If()`, as in the cookbook countdown that ticks a variable until it jumps), or
a one-shot timer whose game callback vnflight cannot read: it keeps its remaining
time while the decision is active. Every other timer (clocks, animations, music,
popups, repeating game callbacks) runs on the game's own schedule and is not reported.
The same rule decides whether a line with auto-advance off still waits for a click:
only a timer that would be held at a decision moves the line on by itself.
A countdown written as `If(cond, Jump(...))` with no else branch (for example
`[SetVariable("time", time - 1), If(time <= 1, Jump("too_slow"))]`) runs in real
time under `auto`: until its last tick that `If()` gives nothing, so vnflight
cannot tell its Jump from any other control's, and the decision is held only when
the Jump appears, with about one tick left. Use `timed_choices` set to `hold` to
pause it from the start.
`hold` holds every game timer during a decision, for a game whose countdowns are
implemented another way; set it in that game's profile, or let its adapter
declare which screens' timers are cosmetic. Dialogue outside a decision keeps its
normal timing, and vnflight's own command timers always run.
State and wait describe a held timer and offer **Let the time run out**. That control
resumes the native countdown; its receipt confirms release, and a later notice
reports the timeout. Use `set timed_choices real_time` or
`"timed_choices": "real_time"` in a profile to let timers run from when the game displays them. A timed single-choice menu
is not automatically selected, because timeout is another possible answer.
With `timed_choices` set to `real_time`, `set timer_start observed` holds the timer until
the first state/wait/action response describing that decision is delivered.
The game then gets the full native delay; reading it again cannot restart the
clock. Internal reads do not start it. Delivery acknowledgments are scoped to
that decision, and a failed acknowledgment is reported without claiming that
the timer started. `timer_start` defaults to `shown`.
Timer descriptions identify native jump/call targets or an adapter-provided
description when available. Game callbacks are reported as unknown; vnflight
does not execute them to predict an outcome.

Some document viewers use Ren'Py's native click-to-continue handler without a
button. When the shim can prove that an outside click reaches that handler,
`state` and `wait` list **Continue (click outside)**. Select it with `act`, just
like another listed control. Covered, timed, hard-pause and custom callback
handlers do not gain this control; `advance` keeps its dialogue/pause rules.

MCP `launch` accepts `save_slot` for the same isolation as CLI `launch --save-slot`. Display-name saves use ASCII aliases; lossy changes to spelling or length include a hash of the full NFC-normalized name. Load a named checkpoint with `load(name="...")` (CLI: `load --name "..."`) using the same name supplied to save, or use the returned physical slot. Do not pass both slot and name. Existing save files are never renamed; older aliases remain accessible by explicit slot. Overwriting any existing slot still requires `overwrite=true`. A different spelling that resolves to the same existing file is refused using the active save filesystem's identity rules. Saving disabled by the game, or a load declined by the engine, reports failure.

Without isolation the game's save folder is shared: the player's own saves and other vnflight slots' saves sit beside yours, as they would for a person playing. Saves belong to the vnflight slot that launched the game, not to one launch: a relaunch, a crash or a restart of the same slot keeps its saves, and its runs share them with no protection from each other. The launcher names the slot: CLI and MCP `launch` take it from `--save-slot` / `save_slot` on a store-URL launch, and a launch that names none uses one default slot for all its launches. Every save the game writes while vnflight runs it records the slot's tag in its metadata, including autosaves, the game's own Save screen and Quick Save, and a name-only save's slot starts with `1-vnf<tag>_`, so two slots saving the same name never collide. `saves()` lists three groups: your saves, other vnflight slots' saves, and the player's saves. Loading a save that is not yours needs `load(slot=..., other=true)` (CLI: `load SLOT --other`); replacing one needs `overwrite=true` and `other=true` (CLI: `--overwrite --other`), while your own saves need only `overwrite=true`. A bare `save()` refuses when its quick save rotation would delete a quick save that is not yours; save with a name instead, or pass `other=true`. These checks cover every copy the save would replace: when the game keeps saves in more than one folder, an older copy of the slot in another folder counts too, even when the game shows the newer one. `saves()` notes such a slot among your saves, the refusal names the older copy, and a save with `other=true` says which older copies it replaced. The `other` choice covers vnflight's tools only: the game's own Save and Load screens, its Quick Save and its autosave behave as the game makes them. An isolated launch's saves are all its own, so none of this applies there.

Older shared saves with six-digit ownership tags stay in place. Two slots can have the same short tag, so use the exact slot and `--other` (MCP `other=true`) to load one. Check its contents before authorizing an overwrite. New tags use 32 hexadecimal digits. The unnamed owner and the explicit slot `vnflight` now have distinct tags. Saves bearing their former shared tag also require the exact slot and `--other`.

When writing or rotating shared saves, vnflight checks each native file against the version it approved. It may temporarily move a file within its folder while checking it. If a sync changes the file, check the affected slots and any reported recovery files before retrying. On Linux, replacing existing shared saves requires a folder that supports hard links.

Shared play also leaves the rest of the game's player data on the player's account, as a person playing would: seen text, unlocks such as galleries and endings, preferences, achievements and playtime. The `1-vnf…` saves sync through the store's cloud like any other save and may not appear in the game's own Load screen; vnflight has no tool to delete them. Running the same install twice at once (for example, playing it yourself while a vnflight slot runs it) is unsupported: both copies write the same save folder and the results are undefined.

Numbered save slots use the game's own Save screen naming: `3` means page 1, slot 3; `2-3` means page 2, slot 3. A listed physical slot always loads as written; only an unlisted numeric slot is translated.

Disabling a game's save/load menu does not by itself disable these tools. Ren'Py's `config.show_menu_enable` and `_game_menu_screen` control menu navigation; its direct file actions, including quick saves and loads, use separate rules. vnflight refuses saving during startup, at the main menu, in a replay, or with `config.save` disabled. Loading is refused in a replay and still goes through the engine's load checks and any save-trust prompt.

Command saves verify the native archive before replacing a file. Existing files are kept until every native file location finishes; a failed write restores them where possible. If restoration itself fails, the result names retained recovery files and reports an unconfirmed outcome. Keep those files and inspect the affected slot before retrying. A save store with no native file location cannot provide this verification and is refused before writing. In a shared store, quick-save rotation requires explicit permission to replace other saves (`other=true` or `--other`) if the game adds a location of its own. A sync could put a player save there between checking the slot and moving the file. Use a named save to avoid rotation. When a game adds save locations of its own beside the native file locations (a cloud sync, for example), the engine writes those as usual and vnflight checks its write in the native file locations only; the JSON receipt counts the others as `unchecked_game_locations`. If a save fails, vnflight leaves the game's copies in place. A sync may have replaced one during the write. Check any location reported as unresolved before retrying. An isolated launch leaves the game's own save locations out of the run (see above), so they never receive its saves; a store that is not the engine's usual multi-location store, with any location other than the private native one, refuses the save. This protects against ordinary write errors; it is not a transaction across disks after power loss. A failed load that has already replaced game state is also reported as unconfirmed and is left to the engine's error screen.

New private launches use a short storage folder derived from the game and save-slot names, reducing Windows path length. Existing private save directories stay at their current paths, including after an interrupted launch. The save-slot name used by the CLI and MCP stays the same.

Private namespace names use 1–128 ASCII letters, digits, `_` or `-`, stored in lowercase; Windows device names are refused on every host. Pre-release folders using mixed-case or non-ASCII names are not migrated automatically. Retain those folders, then explicitly migrate their saves to a chosen valid namespace or prune an unneeded owned slot. Do not rename or overwrite player saves as part of an upgrade.

Commands that await a shim receipt report what the shim actually did. Refused or failed commands exit 1; unconfirmed outcomes exit 3, and invalid CLI usage exits 2. A pending submission that the bridge accepted exits 0 without claiming native completion. CLI text `input` waits for the native input result and the adapter's confirmation hook by default; `--wait` also reads the story that follows. If input is still pending, repeat the same text with `--wait` to resume the saved request; it will not apply the text to a newer prompt. New text goes only to the prompt that was shown: if the game replaces that prompt before the text is sent, nothing is typed and the reply says to read the new prompt with `wait`. In MCP, `input_text` waits by default, while `wait=false` returns after submission. A pending or acceptance-unknown response includes a `request_id`: retry that ID with identical text. Cancellation, supersession, or a user completing the prompt is reported explicitly rather than as successful application of the submitted text. If an action's transaction can no longer be resolved, read `state`; a new nonce does not prove the earlier input failed. With `--json`, output consists of JSON objects; verbs with a follow-up wait can emit more than one object.

For an uncertain generic command, repeat the same tool with its `command_nonce` (CLI: `--command-nonce`) and identical arguments, or omit the arguments to use its saved payload. The client preserves the original envelope before its first send. If the bridge proves it never received that nonce within the original replay window, recovery resends that exact envelope under the same nonce. If the window has expired, or a new client has no saved envelope, recovery only observes retained evidence and may remain unconfirmed. Read `state` in that case; do not replace an uncertain command with a fresh nonce. CLI `poll` exits nonzero when its state read fails; transient failures are retryable.

A game may rebuild an input while the agent is typing. If vnflight cannot verify that the replacement writes to the same destination, it stops the attempt. This includes a replacement custom input value in a native prompt and a dotted field whose owner can only be discovered by running a game property. Read the current prompt before answering again.

For masked input, the saved continuation contains a random attempt ID, with no text or password verifier. Resuming it observes the original submission; retry text is neither compared with an accepted secret nor sent again. The response reports `previous_input_confirmed` separately and says the supplied text was not submitted; it never confirms that new value. After an interrupted `reset --bridge`, the next invocation reconciles that reset. If it had already completed, the CLI says “previous reset already applied; no fresh reset performed”; invoke it again to reset the current state.

When the game crashes into Ren'Py's exception screen, `state` and `wait` start with a `GAME ERROR` note and the screen's buttons (Ignore, Reload, Quit…) become actionable. `act Ignore` usually resumes play; the note clears once the story moves again.

CLI `poll` shows the raw event stream and retains newly observed story for the next `wait`, including across CLI invocations. `wait(timeout=0)` performs one bounded read without waiting for more events.

When a generic command times out, the client retains its identity for a late receipt. The next `wait` reports the eventual success or failure once, including a confirmed save's slot. This also survives a CLI restart. Receipt notifications retain the latest 128 identities; explicit `command_nonce` recovery remains available independently.

Every other verb (navigation such as `back`, `advance`, `rewind`; setup such as `games`, `install-shim`, `set`; diagnostics such as `inspect`, `poll`, `cmd`) is listed in [CLI.md](CLI.md).

`rewind`, `replay` and starting skip respect the current screen's command bindings. If a screen captures that command or attaches a custom callback, use its visible controls or leave the screen first. A callback can affect the game even with `capture=False`, so these commands do not silently skip it. An unusually large or unreadable screen can also cause a refusal when its command permissions cannot be verified.

## MCP server

The bridge accepts loopback HTTP connections only. The connected AI client may send story text and screenshots to its model provider, depending on its configuration.

```bash
python dist/vnflight.py mcp --capabilities play,lifecycle
```

With no bridge or session supplied, this starts a private bridge, kept alive between games. The agent can choose a configured game and launch it. On the private bridge, `launch` first stops the game the session is playing (unsaved progress is lost) and starts the new game with auto-advance on. A failed private startup refuses rather than attaching to a shared bridge. MCP cleans up games it owns on exit; a later `bridge_connect` cannot change which games cleanup owns. If MCP is hard-killed, its private bridge exits after its captured creator process is confirmed dead and no pending or live game reservations remain, followed by a ten-second grace period. An unknown process identity keeps the bridge running for manual recovery. An unexpected bridge exit requires explicit recovery; the MCP server does not silently restart it.

Cancelling an MCP call stops further observation after the current bounded read.
It does not undo an action, input, save, or other command already submitted.
Launch, stop and bridge changes finish their ownership and cleanup work.
Within the same MCP session, the next ordinary tool call first returns the
cancelled call's eventual result, including any story text it read. That reply
sets `requested_tool_was_run: false`: the new request has not executed. Read the
recovered result and current state before deciding what to do next. If the worker
is still finishing, the reply says so; `stop` and `bridge_connect` stay available
for recovery. Retained replies contain the normal public result, with masked
input redacted, and are not persisted across an MCP process restart.

After its owned games and private bridge have stopped, MCP removes that bridge's
temporary journals and session credentials. Game saves remain in their recorded
storage. Interrupted cleanup retains the ownership record for the explicit
`stop --bridge-only` recovery described below.

Default operator CLI commands target `http://127.0.0.1:8385`, so `slots`, `state` and `stop` do not reach a default MCP's private game. To keep operator oversight, launch the game from the CLI and delegate its reservation:

```bash
python dist/vnflight.py launch my_game
python dist/vnflight.py delegate my_game --out-session-file "<data-dir>/sessions/agent.json"
VNFLIGHT_SESSION_ENVELOPE="<data-dir>/sessions/agent.json" python dist/vnflight.py mcp
```

Replace `<data-dir>` with the configured vnflight data folder. When overriding it with `VNFLIGHT_DATA_DIR`, pass that same value to the MCP process as well. Each delegation writes a new file: `delegate` never overwrites an existing session file. For the next launch, pass a new `--out-session-file` (for example `agent-2.json`), or delete the old file once the agent using it has stopped.

A session file contains credentials. Keep it private and give it only to the intended agent. The delegated file contains the selected slot binding and secret, with no admin, launcher or local process-kill ownership. The operator retains its original session. `--slot` selects a reservation already present in that file; it never discovers somebody else's slot. `--bridge` requires a provisioned agent session for that bridge.

Session documents record their principal. An agent's `--session-file` or MCP `bridge_connect(session_file=...)` must identify its provisioned `VNFLIGHT_SESSION_ENVELOPE`; it cannot select an operator file or another agent's envelope. Operators may still select an agent-owned session for explicit cleanup. Version-1 documents are refused with a re-provisioning message; retain old ownership records until their processes have been cleaned up with the matching older build.

New session and operator credential writes apply owner-only file permissions
before writing secrets (owner and SYSTEM on Windows), then replace the old file.
A failure to apply those permissions refuses the write. This does not isolate
an agent running as the same OS user.

Windows session readers briefly share the writer's lock, so atomic replacement does not race an open reader. Reads performed inside an already-held lock do not acquire it again.

When a session contains several live games, commands without a selector refuse and list them. Use a numeric `--slot`, a unique game ID, or `--slot latest:<game_id>` for the newest non-ended reservation for that game in this session. On Linux and macOS, use a dedicated session directory with mode `0700`; vnflight creates missing directories privately but does not change permissions on an existing shared directory.

Reservation identities use the configured game ID, ignoring case but preserving
punctuation and Unicode spelling. Registration, authenticated game routes and
session selection share that rule. Friendly discovery can also ignore separators
and Unicode presentation differences, but refuses ambiguous names; it does not
change a credential's identity. Use the exact configured ID or numeric slot when
selecting a reservation.

For a stdio MCP client, use:

```json
{ "mcpServers": { "vnflight": {
    "command": "python",
    "args": ["C:/path/to/vnflight.py", "mcp", "--session-file", "C:/vnflight-data/sessions/agent.json"],
    "env": { "VNFLIGHT_DATA_DIR": "C:/vnflight-data", "VNFLIGHT_PRINCIPAL": "agent",
             "VNFLIGHT_SESSION_ENVELOPE": "C:/vnflight-data/sessions/agent.json" } } } }
```

`--capabilities` selects the exposed tools; it does not grant bridge credentials. `play` is the default and has no launch or stop tools. `--tools` further narrows that tool list.

Tools by capability:

- **play**: `wait` (read until a decision), `act`, `adjust` (set a slider), `drag` (drag a source onto a target), `input_text`, `state`, `info` (the game's status, stats, inventory and adapter blocks), `sections` (show a folded screen section, or set which sections replies fold), `transcript`, `screenshot`, `back`, `back_all`, `advance`, `rewind`, `replay`, `saves` (list saves), `save`, `load`, `set_profile`, `auto_skip` (skip single-choice menus, on by default), `set_format` (output format for every tool's result, and whether crash anomalies are reported), `recover_transport` (inspect or retry suspended receipt delivery).
- **lifecycle**: `launch` (with a `debug` option like the CLI flag), `stop`, `games`, `bridge_connect`.
- **diagnostic**: `inspect`, `progress`, `save_scan`.
- **admin**: `command` (raw game commands).

A manual screenshot outlines the visible buttons and choices from the last decision you received.
Numbers match that reply, including when navigation sits between numbered controls. Compact controls
use short labels when they fit. Hidden, stale or unlocatable controls get no mark. The marks cost no
extra call or image pixels. Automatic images stay clean so later controls never annotate an earlier scene.

An unnamed image button with a known position gets a name such as `[image button, top left, x92 y51]`.
The coordinates are its center on the game's virtual screen. Use its number, unique exact name or id.
Buttons with the same center can share a name. Use the current numbers to distinguish them.
If several buttons cover the full screen, the screenshot badges identify their shared area.
Removing a neighbor may change the number but leaves a stationary button's name alone.

Output format: Every MCP tool returns text when the format is text or quiet, friendly JSON when it is json, and the unchanged JSON envelope when it is debug; screenshot returns an image in all formats; listed exceptions: none. Text and the CLI share one wording per tool. The JSON fields per tool are in PROTOCOL.md.

The MCP tools and CLI share gameplay handlers for waiting, state, actions, input, save/load, profiles, and transport recovery. CLI adapters handle argument parsing, output, process lifetime, and persisted checkpoints. Discovery and installation use library helpers.

MCP arguments follow their advertised JSON types: use `false`, not `"false"`, and omit optional fields instead of sending `null`. `wait` and `input_text` accept a fractional `timeout` in seconds. Action tools (`act`, `adjust`, `drag`) use `result_timeout`; CLI action commands retain their `--timeout` flag. All MCP waits are bounded by the remaining call budget: 5 minutes by default, `VNFLIGHT_CALL_SECONDS` (60-600) to change it.

By default `act()` and `wait()` read until a decision, an ending, 20 seconds
without new story or 240 seconds total, including up to three seconds for
preparing the reply. To read shorter chunks, set
`VNFLIGHT_STORY_WINDOW_SECONDS` or call `set_format(story_window=45)`.
`VNFLIGHT_WAIT_IDLE_SECONDS` can shorten the idle limit to 10–20 seconds.
The CLI `wait` command streams in its own loop until a decision or its `--timeout`,
printing as it goes, so it has no idle exit.

To use the full budget, the MCP host must allow at least the call budget per
tool call (300 seconds by default): vnflight reserves the final 5 seconds for
returning the result. For Claude Code set `MCP_TOOL_TIMEOUT` (milliseconds,
e.g. 330000). A host
with a shorter timeout can cancel the call sooner. Cancellation does not undo
work already accepted by the game; retain its nonce and check the result.
Nonce-matched commands, including saves and adapter commands, wait for the
remaining caller budget and return immediately when their receipt arrives.
Direct `BridgeClient.command()` calls without a deadline use a 45-second
confirmation window.

Game processes inherit only the OS, display, locale and runtime variables listed
in `credentials.py`; API keys, service tokens and the agent's Python import path
are not forwarded. Agent processes retain their own service configuration.
The shim consumes its launch token from the environment and keeps it in
process memory for engine reloads, so programs started by the game do not
inherit that token.

MCP marks a result `isError: true` when the tool fails, such as an unreachable bridge, a failed read, a missing or expired claim, or an internal error. Game refusals remain normal results with `isError: false`: inspect the body's `action_outcome` and details for disabled choices, a called screen refusing Back, unverified clicks, or binding refusals. A normal MCP envelope does not by itself mean the action succeeded.

`input` waits briefly for native confirmation by default; `--wait` also reads the story that follows. A modal overlay returns an explicit blocker while retaining the accepted input; dismiss the overlay to let that same input resume.

Endings and lifecycle changes arrive as lines in the story, in order, with no
separate flag: `[Ending reached: ...]` (from a game adapter),
`[Ending reached (inferred: the game returned to its title after play).]` (a
generic guess for games without an adapter), `[Returned to the title.]`, and
`[Game loaded: ...]` / `[Game rolled back: ...]`. Both name the line the game
landed on when there is one: a load's notice ends with `It opens on the line: ...`
(the saved line, or a menu's spoken question, which the game shows again but
which is not repeated as new story). After an ending the game is
still running: `wait` shows the title's buttons or a title-side prompt as usual.
Whether to stop is the caller's choice; `vnflight wait` stops on a fresh ending
unless `--continue-after-ending` is given. JSON results list the endings and
lifecycle rows they delivered in `endings` and `lifecycle`.

If a game quits while the agent is thinking, `wait` delivers its retained final
lines, then the closing line (`[Game closing (quit).]`, `[Game process gone ...]`
or `[Reservation ended; game exit unconfirmed.]`) and reports `stream_closed`.
The original session can read this while the same bridge remains running, until
the bounded archive is evicted. This does not permit further actions or replace
the owner's process cleanup. `state` reports the closed stream without live
controls; use `wait` to receive any unread final lines.

Loads and rollbacks leave visible timeline markers in both `wait` and the
transcript; the marker identifies where the restored scene begins. Earlier
lines remain as history (`transcript`, CLI `history`). Story you had not read
yet when you loaded is not shown after the load; the reply says how many lines
that was; the transcript keeps them unless a new game run started since. After a connection problem or a game restart, an earlier
line or inventory/stats change can reach vnflight after later ones. A result then
shows it in a block headed "(arrived late after a connection problem:)" (or "after
the game restarted"), not as a result of your action; `transcript` shows it in
story order.
A failed launch after spawning returns its reserved slot
for cleanup. If the captured process has exited, vnflight also checks the install
claim's runtime census before reporting an early exit, because a launcher may
have handed off to a still-running child.

On custom screens, input targets the editable field named by the pending prompt.
If several fields are editable, prompts offer unfilled fields in screen order.
A completed field does not close a form that has its own confirmation button.
Character, length and pixel-width limits come from the game's input widget; the
result reports the accepted text. A custom Cancel return is preserved for the
game and is not reported as successful text submission.

`stop my_game` or `--slot N stop` uses that reservation's credential. A refusal from the matching live bridge vetoes a local kill. If the reservation ended or the bridge disappeared or changed, cleanup can stop only the exact process recorded by the owning session, checked by PID, creation time and executable. A delegated session can request native quit but cannot force-kill. Bare stop refuses. `stop --bridge-only` requires the owning bridge record and a confirmed empty bridge.

An uncertain process identity or install cleanup check cannot prevent authenticated
release of the bridge reservation. If native quit or a local cleanup attempt cannot
confirm the game's exit, `stop` releases the slot but retains the installation
claim and ownership record. After a quit or signal was sent, the result is
unconfirmed (`stop_cleanup_unconfirmed`, exit code 3, MCP error), the same as any
stop cut short after signalling; without one it succeeds with
`cleanup_unconfirmed` and a warning. Either way the game may still be running.
This prevents another agent from starting on the same install while a delegated
launcher may still be running.
Run `stop` again after the game exits to finish that cleanup.

Unconfirmed cleanup is also retained by the bridge, so a delegated stop cannot
make the operator's bridge appear safe to close. Process observations prove exit
only; they never grant permission to signal a process. If exit cannot be verified,
an operator can explicitly use `stop <game-or-reservation> --abandon-unverified`.
This refuses known-live processes and live bridge reservations, never sends a game
command or process signal, and releases that launch's installation claim. It keeps
a timestamped `cleanup_abandoned` record and warns that the game may still be
running. A reachable bridge requires operator admin credentials for this override;
delegated sessions and MCP tools cannot invoke it.

A running shim stops polling after a terminal slot refusal (HTTP 403 or 410), logs the reason once, and does not adopt another launch file. Clean up the old owned game and relaunch it. A brief network timeout alone does not retire the shim.

After a bridge restart, operator sessions are kept separately for each bridge identity. To clean up an old owned game, supply its old `--session-file`; a new default session does not inherit old process records. Stop retains uncertain records for retry.

If a private MCP process was hard-killed, locate its session and matching `.bridge.json` ownership record under the configured data folder. Clean up its recorded games with `--session-file <file> stop <slot>`, then use `--session-file <file> stop --bridge-only`. This signals only the recorded bridge process; a live private bridge must report that it has no reservations. A recycled PID is treated as the original process having exited, without signalling its replacement.

At shim registration, the bridge also captures process creation identity when it
can. If the executable query fails, that smaller record still lets the watchdog
recognize the original process exiting or its PID being reused. It does not grant
permission to terminate a process. If creation identity itself is unavailable,
the watchdog waits for a confirmed exit; it never adopts a later process as the
original owner.

New launches also trim old local reservation credentials and their drag-history files,
keeping at least the newest 128 records. Removal requires the bridge to confirm
that the credential's reservation has retired beyond its recovery window.
Unavailable results or an offline bridge do not authorize removal. Records with
unfinished process or installation cleanup remain. A configured data directory
may be a junction or symlink; cleanup resolves that root and refuses links below
it or a root that changes while retirement is being checked. CLI operations on
different slots use separate locks. Finished slot-lock files are removed under a
persistent admission lock; a later invocation reclaims markers left by a crash.
The admission lock also protects global resets, which wait for live slot calls.
An older CLI's still-held lock is retained until it releases it. Admission locks
remain persistent; they are not age-based cleanup targets.

Starting or stopping an operator bridge also checks up to eight older session
records for that endpoint. An empty session and its administrator credential are
removed only when their recorded bridge process is provably dead. Current,
unverified, busy or linked records stay. Sessions with reservation history remain
available for historical transaction reads, including reservations marked ended,
until a completed archive compaction proves that all their results have retired.
That proof must match the recorded archive store and its unchanged index. Missing
or damaged evidence, legacy sessions without a store identity, and unfinished
process or installation cleanup preserve the credentials.
A small per-endpoint cursor advances past retained records, so they cannot keep
older eligible sessions out of every subsequent scan.
The bridge ownership note records an interrupted credential cleanup so it can
resume; journals and game/save folders are not removed by this maintenance.
Unused session locks are reclaimed under a shared admission lock after their
documents disappear. Busy, linked or unrecognized lock files stay. A later scan
also handles locks left by interrupted cleanup. Each directory keeps one small
admission lock so a waiting writer always opens the current session lock.

Bridge journals and archives live under `<data-dir>/bridge/logs/endpoints/`, independently of your working directory. Owned bridge startup output is saved in `<data-dir>/bridge/startup_<bridge-id>.log`. `VNFLIGHT_BRIDGE_LAUNCH_ID` is an internal per-process identity, not a persistent configuration setting. Do not pin or reuse it: a later bridge with the same id is not refused, but it reuses the old operator session, and a game still running from the earlier bridge can then no longer be stopped through vnflight.

### Credential migration

Authentication is mandatory. Raw `--token`, `--reservation-token`, `--replacement-token` and `VNFLIGHT_TOKEN` are retired. Normal operator launch provisions the required credentials automatically in the configured data folder; `VNFLIGHT_DATA_DIR` overrides that folder. The shared `.vnflight_state.json` stores reading continuation only.

Installation ownership records are the exception: they stay in
`~/.vnflight/install-claims` for the current user, independently of
`VNFLIGHT_DATA_DIR`. All sessions must consult this shared registry so separate
data folders cannot launch two agents into the same installation.

Tools that start CLI agents provide `VNFLIGHT_PRINCIPAL=agent`, `VNFLIGHT_SESSION_ENVELOPE` (an absolute session-file path), and the same `VNFLIGHT_DATA_DIR` used to create it. They strip operator admin credentials. Agent calls never discover credentials from operator files. External shell tools from an MCP host are not children of vnflight: unless that host provisions these variables, they run as operator CLI calls. The private MCP bridge remains separate from their default target.

One reservation is a trust domain: the shim and clients given its slot secret can control that game. Nonces are identifiers, not authorization. Admin inventory/reset and launcher provisioning are separate roles; an admin credential does not implicitly authorize game actions. Explicit typed credential files are available for integrations; see [CLI.md](CLI.md) and [PROTOCOL.md](PROTOCOL.md).

These restrictions govern vnflight's credential resolution and bridge requests.
They do not isolate a shell agent from other programs running as the same OS
user. Such an agent can read that user's accessible files, including operator
credential files, regardless of which session vnflight delegated. Private or
per-agent data folders help prevent accidental sharing but are not an OS security
boundary. Keeping tokens only in process memory would not guarantee isolation
either; process inspection depends on OS permissions. Use separate OS accounts
with appropriate file/process permissions, or an enforced sandbox, when an agent
must not access the operator's resources. Include network endpoint access in
that isolation: loopback HTTP does not authenticate the bridge server, and a
local process taking over a dead bridge's port can receive subsequent shim
requests. See the transport limitation in [PROTOCOL.md](PROTOCOL.md).

## Timing profiles

With `auto_skip_single_choice` enabled, a stable game screen with one
operable story exit can also continue automatically. This can commit the
only story choice before you see it. Turn the setting off to choose it
yourself. Navigation and info rows do not count as alternatives. Timed
decisions, visible disabled alternatives, input, overlays, title and
ending screens, rewind holds and adapter vetoes keep control with you.
The reader reports the automatic selection after the click runs.

Profile-controlled text speed, transitions and auto-forward preferences are temporary.
Turbo and fast-forward take precedence over the profile's text speed; disabling one
reveals any remaining feature's setting. Releasing the last owner restores the player's
original preference. Turning off shim auto-advance restores the player's original
native auto-forward setting (which may itself be on). Disabling the shim or quitting
restores all owned preferences. If a process is killed after Ren'Py saves overridden
values, the installed shim restores their saved originals at the next startup, even
when the shim is disabled for that session.

With `allow_user_override=true` (turbo/hybrid), changing a controlled value in
the game's preferences survives routine refreshes of active features. Enabling
a new feature or changing an active feature's claimed value applies the winning
claim again, but keeps your edited value as
the restoration target when all claims are released, including after a killed
session. The latest deliberate setting wins, yours or the agent's: when a feature
applied over your edit ends (a rewind hold, fast-forward, turbo), your edit comes
back rather than an older feature's value, unless the agent explicitly changed that
setting after you did. With `allow_user_override=false` (external), edits do not replace the
saved restoration value: refreshes reapply the claim, and release or crash recovery
restores the saved value. Switching into external mode retains edits already
accepted in interactive mode, but ignores subsequent edits while external.
Detection compares the live value with the last value the shim wrote;
selecting exactly that same value cannot be distinguished from leaving it alone.
Disabling the shim temporarily releases its preferences. Re-enabling reapplies
the configured features, including fast-forward.

Profiles in `vnflight.json` bundle the shim's delays: auto-advance and post-action delays, click timing, reading speed, and whether the user can still click (`allow_user_override`). The shipped profiles are:

- `turbo`: fast; the user can still click.
- `external`: fastest; fast-forward on, user clicks blocked.
- `hybrid`: slower and watchable; dialogue advances with Ren'Py's auto-forward.
- `hybrid_text`: like `hybrid`, but each line advances once its text has revealed, after a 1 s hold (`post_reveal_hold`).
- `hybrid_audio`: currently the same pacing as `hybrid`.

Apply one with `set --profile turbo` or the `set_profile` tool; `default_profile` in the game entry applies one automatically at launch. The name `default` is reserved: it puts every setting your profiles use back to the shim's built-in value, except launch-only policy and the visual settings (`see_visuals`, `visual_*`, `screenshot_*`).

Before an action runs, the observation pause shows its target the way the game
shows a hovered control: a button (including choice-menu rows, text buttons and
image buttons) takes its own hover style or image. Only the look changes: the
game's hover code (`hovered` actions, hover sounds, tooltips) does not run, and
real focus stays with Ren'Py. The `selection_outline` setting controls the
yellow outline drawn around the target: `fallback` (the default) draws it only
where the hover look cannot apply (a control that is not a button, or one with a
custom style prefix) or while another control under the real mouse also looks
hovered; `always` draws it around every target as well; `off` never draws it.
Use `set selection_outline always`, or `"selection_outline": "off"` in a profile.

In external mode, a request timeout reports that the game is still waiting for an
agent. It keeps the human-input restriction in place. Set `allow_user_override`
to `true` explicitly when handing control back to the player.

A launch turns auto-advance on (CLI and MCP alike); `launch --no-auto` leaves it
to the game's profile instead, for line-by-line play with `advance`.

`auto_advance` controls advancement now; `auto_advance_on_start` separately
controls whether entering a new game enables it. To keep dialogue paused across
New Game, set both to false (after applying any timing profile):

```text
python dist/vnflight.py set auto_advance false
python dist/vnflight.py set auto_advance_on_start false
```

With auto-advance off, the game holds each line until `advance()`. A `wait()`
on such a line returns about a second after it (with the line, or with the
note to call `advance()` when nothing new came) instead of waiting out its
inactivity window.

## Adapters (mods)

Adapters contain executable Python code that runs inside the game process, with the game's access to your computer. Review unfamiliar adapters and install only code from sources you trust. Hash verification checks file integrity; it does not establish that the code is safe.

To download a snapshot instead of cloning the adapter repository ([vnflight/mods](https://github.com/vnflight/mods)):

```text
python dist/vnflight.py fetch-mods --output path/to/mods-snapshot
```

With no URL and no digest, the command uses the snapshot pinned under
`mods_snapshot` in `vnflight.json`: the template carries the manifest URL
and SHA-256 of the adapter snapshot this vnflight release was tested with,
and both are refreshed with each release. It prints the URL and digest it
is about to use and asks before downloading (the global `--yes` skips the
question). Nothing ever fetches that snapshot implicitly. To take a
snapshot from somewhere else, give both explicitly, and they win as
written:

```text
python dist/vnflight.py fetch-mods https://HOST/REPO/RAW/COMMIT/manifest.json --sha256 TRUSTED_MANIFEST_SHA256 --output path/to/mods-snapshot
```

Use an immutable commit URL and obtain the manifest digest from a trusted
release channel. SHA-256 is an integrity check, not a publisher signature.
The command verifies the manifest and every adapter, refuses HTTP redirects
away from HTTPS, and publishes only a complete snapshot. The output directory
must not exist. Downloads are size-limited and use a shared time budget.
It neither changes your configuration nor installs or executes code.
Remote manifests must include a `license` entry naming `LICENSE` with its
`sha256`; the license is downloaded and verified alongside the adapters.
Set `mods_manifest` to the returned local manifest path, then run
`install-shim`. Fetch updates into a new directory and switch configuration
explicitly after stopping the affected games. Observation tools never fetch.

Each adapter entry may include `"requires_shim_api": 1`, a non-negative integer
minimum for the shim's Python helper API. It is not the Ren'Py or bridge protocol
version. `fetch-mods` checks every adapter in the snapshot before downloading its
files; `install-shim` checks the selected game's adapters before replacing any
installed files. Both use the source shim selected by `--games-dir` (or the
shipped source shim), not the older copy in the game. Update the core and source
shim together if the required API is newer. A shim without an API declaration
counts as API 0; an adapter without a requirement is assumed to need API 1. Explicit local
`mods` entries support the same field and take precedence over the manifest.
Runtime adapter guards remain a backstop. `--no-mods` installs only the shim and does not check adapter requirements.

Some games cannot be read from the generic scrape: buttons drawn as images, custom inventory or stat screens, modal panels that replace the scene, progress that only exists in game variables. An adapter is a small Ren'Py file that teaches the shim about one game: it names buttons, filters noise, exposes stats and inventory, registers overlay screens and adds game-specific commands. The config keys and CLI flags call them mods (`mods`, `mods_manifest`, `--no-mods`, `fetch-mods`); the two words mean the same file. Adapters are unofficial compatibility layers: not affiliated with or endorsed by the game's creators, they contain no game assets, and they only make a locally owned copy easier to read for an agent.

Without an adapter, the agent reads the story, menus, called (awaited) screens, modal panels, registered overlays and every screen's buttons. Text on other shown screens (a HUD counter, a non-modal panel a button opened, a countdown's caption) is not scraped by default: the shim's `scrape_screens` setting is off and game adapters turn it on where a game needs it. `set scrape_screens true` turns it on for a session; it sends those screens' text to the agent as well.

Adapters are distributed separately, in the adapter repository, which carries a `manifest.json` listing, per game id, its adapter files, their install names and a sha256 hash of each. Point the config at it once, outside the games list:

```json
"mods_manifest": "C:/path/to/mods/manifest.json"
```

The path is absolute or relative to `vnflight.json`; it is never a URL. A game entry with no `mods` key then takes its adapters from the manifest entry for its id (`"adapters": "<other id>"` reuses another entry, for a second config entry of the same game). Each file is checked against its hash before anything is installed; a mismatch or a missing file refuses the whole install (shim included) and says why, so a game is never left with half its adapters. `--no-mods` installs the core shim alone if you need to play on regardless. `python dist/vnflight.py games` shows where each game's adapters come from.

A game entry can also map its adapters itself, and that list wins as written:

```json
"mods": [ { "source": "C:/path/to/mods/roadwarden.rpy", "target": "vnf_inventory_stats.rpy" } ]
```

`source` is absolute or relative to the folder holding `vnflight.json` (or `--games-dir` when given); `target` is the file name inside the game's `game/` directory and must start with `vnf_` so the installer never overwrites a game file. An empty `mods` list means no adapters, whatever the manifest says. Writing a mod is covered in the developer guide.

An explicit adapter path still retains its matching manifest's `requires_shim_api`
and `sha256` checks. This includes a `manifest.json` beside the source or one
directory above it. After editing an adapter locally, review the change and update
that source entry's SHA-256 in your local manifest before reinstalling. On
PowerShell, `(Get-FileHash -LiteralPath C:/path/to/mods/roadwarden.rpy -Algorithm SHA256).Hash.ToLowerInvariant()`
prints the new hash. Keep any new API requirement in the manifest too.

`install-shim` displays each adapter's source file and SHA-256 and stores them in
`game/.vnflight-install.json`. If that file belongs to a manifest, its path and
hash are included too. Snapshots downloaded by `fetch-mods` also record the
requested HTTPS source URL and, for a full commit URL on raw GitHub, its commit.
URL query strings and fragments are omitted. Older downloads and local copies
without download metadata show only their local origin. This metadata records
provenance, not whether the code is safe; normal file/hash checks still apply.
The project maintains only its own pinned adapter snapshot. Third-party adapter
code runs with the game's permissions and remains the installer's responsibility.

## Bridge archive recovery

If bridge startup reports an invalid archive-index row, keep
`transaction_archives.jsonl` and its journals intact. Restore a known-good index
or repair the reported complete row before restarting. Deleting the index can
reuse old slot numbers and lose receipt recovery. An incomplete final write is
repaired automatically; a corrupt complete record requires operator repair.

## Save compatibility

Use `saves()` in MCP or `python dist/vnflight.py saves` to list the current game's
physical save slots and display names without loading them. This includes compact
`n-…` slots generated for long names. Pass the returned slot to `load`, not its
display name. Results are paginated: use `offset` and `limit` (CLI `--offset` and
`--limit`) to read later pages. The listing uses the game's current save directory,
including the private directory when isolation is active. In a shared save
directory it lists your saves, then other vnflight slots' saves, then the
player's; each JSON row carries `owner` (`own`, `slot` or `player`), and the reply
`own_total` and, for the newest quick save, `quick_load_owner`.

On Ren'Py versions that check save signatures, loading a save from another device
can pause at an engine permission prompt. `load` reports `load_permission_required`;
it does not approve the prompt. The operator should review it. After answering in
the game, resume observation using the same `command_nonce`, rather than starting
another load.

Ren'Py saves can pickle references to the shim's objects. Before sharing a save, or before uninstalling the shim, scan it:

```bash
python dist/vnflight.py save-scan path/to/save-or-directory --recursive
```

The scan searches save-file bytes for likely shim-related references, including `vnflight`, `vnf_`, and legacy names. It reports matches without loading the save into Ren'Py or modifying it. Matches can help identify saves that may depend on the shim; no matches does not guarantee that a save will load after removal.

`save_scan` reads the supplied path with the MCP server user's filesystem permissions and can return matching byte snippets. Its path is not restricted to the active game's save folder. The default `play` capability excludes this tool; enabling `diagnostic` grants this local save-file access unless `--tools` excludes `save_scan`.

For each ZIP save, the scanner examines up to 256 entries and reads up to 64 MiB of decompressed content, with a 16 MiB limit per entry. A skipped entry or an early stop makes the result incomplete. Matches already found remain in the report.

The MCP `save_scan` tool returns an incomplete result after 20 seconds. If an operating-system read remains blocked, later scans report busy until that read finishes; they do not start additional workers. The CLI scan above can be used for a longer scan.

## Removing the shim and adapters

Stop the game and cancel any pending store launch. Back up your saves, including
`game/saves/` if present. Run `save-scan` above to check for dependencies before
removal. Keep saves and persistent data. Steam's [Verify integrity](https://help.steampowered.com/en/faqs/view/0C48-FCBD-DA71-93EB)
checks the game's own files and can leave added files in place.

Check the following paths under the installation and remove only files you
recognize from your vnflight installation.

1. Remove `game/vnflight.rpy` and `game/vnflight.rpyc`.
2. Remove each installed adapter's `game/vnf_*.rpy` and corresponding `.rpyc`.
   Check the individual `target` names in your configuration or manifest.
3. Remove the installation receipt `game/.vnflight-install.json` and, if you
   created it, the debug marker `game/vnflight_debug.enabled`.
4. Remove any remaining `game/vnflight_launch.json`, `game/vnflight_launch.json.lock`
   and `game/vnflight_registration_*.json` files.
5. Clear generated `game/cache/*.rpyb` files so Ren'Py rebuilds its bytecode
   cache on the next launch.

An interrupted launch can leave temporary files in `game/` matching
`vnflight_launch.json.tmp-*`, `vnflight_launch.json.claim-*` or
`vnflight_registration_*.json.registration-*`. Remove these only after the
launch has stopped. If installation was interrupted, keep `game/.vnflight-install-*`
and any `.vnflight-adapter-backup-*` folder alongside `game/` until you have
checked whether you need the backups.

Diagnostic logs normally live in the **installation root**, one folder above `game/`: `vnflight_anomalies.log`, `vnflight_debug_current.log`, `vnflight_refusals.log` (snapshots written when an action is refused or its outcome is uncertain, even with debug off), and their `.1` backups. Each family retains at most two 1 MiB files across launches. Older `vnflight_debug_*.log` files are left untouched. Private launches put all three logs in the recorded `debug_logs` directory. Refusals that vnflight decides before the game sees an action are recorded separately, in `diagnostics/core-refusals-*.log` under the session data directory (`VNFLIGHT_DATA_DIR`), bounded to two 1 MiB files. Remove those diagnostics if no longer needed, then launch normally through the executable or store launcher.

Changing the adapter configuration takes effect on the next ordinary reinstall, which moves obsolete managed adapters out of the game folder. `install-shim --no-mods` skips those changes and leaves previously copied adapters in place. Keep the backup and restore the same shim/adapters if a save depends on them.

Update the core and adapters as a matched pair. An adapter
that requires a newer shim API refuses initialization with a reinstall message.
`--no-mods` does not make an incompatible installed adapter safe to load: remove
that adapter and its compiled copy, or reinstall the matching pair.

## Troubleshooting

- **Steam opened but vnflight says “The game has not registered”.** Bring Steam to the
  foreground. A prompt about another device, a launcher dialog or a cloud
  conflict can block startup. Check which saves you want to keep before
  resolving a conflict. If the game starts, run `wait` in the same session.
  If Steam keeps reporting play on another device and the game is already set
  up for offline play, try [Steam Offline Mode](https://help.steampowered.com/en/faqs/view/0E18-319B-E34B-B2C8)
  on the next launch.
- **The game never started and `stop` says the exit is unconfirmed.**
  The slot can be released while vnflight still holds a cleanup record.
  Cancel any pending launch in Steam and confirm the game is closed.
  Repeat `stop ddlc` in the same session (substitute your game ID), then
  check `slots` before launching again.
- **`launch` refuses: installed shim is stale.** Run `install-shim` again (with `--always-on` if the game needs it) and restart the game. The installer refreshes its own compiled files.
- **"Multiple games in this session."** Add `--slot <game_id>` (or `--slot latest:<game_id>`) before the verb, or stop the extra game explicitly.
- **Credential refusal on `stop` or `slots`.** Use the session that owns the reservation, or the operator session for administrative inventory. vnflight does not resolve operator credentials for a delegated agent; this is not protection against a same-user shell reading files directly. After a bridge restart, pass the old owning `--session-file` for cleanup; uncertain process identities remain untouched.
- **`GAME ERROR` in `state`.** The game raised an exception. `act Ignore` continues past it in most cases; `act Reload` restarts the script; save first if the game allows it.
- **Story text seems to repeat or skip.** CLI invocations persist their reading cursors in `.vnflight_state.json` in the per-user vnflight data directory (`%LOCALAPPDATA%\vnflight` on Windows, `~/Library/Application Support/vnflight` on macOS, or `$XDG_DATA_HOME/vnflight`, defaulting to `~/.local/share/vnflight`, on Linux). `VNFLIGHT_DATA_DIR` overrides this directory; `reset` clears the selected bridge's client state. If the directory cannot be created, the CLI falls back to storing state beside the package. MCP sessions keep their own cursor in memory.
- **MCP tools answer `no_game_bound`.** No game is connected to the session: launch one from the CLI first, or give the server `--capabilities play,lifecycle` and call `launch`.
- **Nothing happens after `act` on a button.** Some buttons open a panel instead of advancing the story; run `state` to see it, then `back` or `back_all`.
- **Delivery is suspended.** Inspect with CLI `recover` or MCP `recover_transport`. Once the bridge is available, `recover --retry` / `recover_transport(retry=true)` retries the retained receipt or request without repeating the game action. Permanent rejection requires correcting the installation and restarting the game. Update the bridge and shim together. Undelivered game-side data is held in memory and does not survive a game restart.


On Linux, owned-process cleanup records the kernel start ticks and boot identity;
wall-clock changes do not affect ownership. Older Linux session records containing
only a wall-clock creation time cannot safely authorize a signal. If their process
is still running, stop it directly before retiring that old reservation.


Remote settings use declared types and ranges. Both polling intervals must be finite
and between 0.01 and 60 seconds; invalid values are refused before mutation.
`enabled` is local-only: remotely disabling polling would prevent its acknowledgement
and any later command from arriving. Use `stop` to end an owned session instead.
MCP `launch` without a timeout chooses a connection window up to 90 seconds that fits
the remaining synchronous tool budget. An explicit longer window is refused before launch.
CLI `launch --timeout` accepts at most 900 seconds, the pending reservation lifetime.
MCP `stop` allows up to 90 seconds within its remaining tool budget. If its CLI child
times out, the result is unconfirmed: the game may already have stopped, and the
session binding remains available for inspection and cleanup.

Automatic advancement pauses while a registered blocking overlay or game menu is open. Close the panel with its visible control or `back` to resume; passive overlays do not pause dialogue.

### NixOS

The repository is a Nix flake. Its `vnflight` command runs vnflight (with the `mcp` package for MCP mode) inside an FHS environment that carries the libraries Ren'Py's bundled runtime loads (OpenGL, X11, Wayland, audio). Games started by vnflight run in the same environment, so a Ren'Py SDK or a built game's own `.sh` launcher starts without a wrapper:

```sh
nix run github:vnflight/vnflight -- --version      # one-off
nix profile install github:vnflight/vnflight       # puts vnflight on PATH
```

The installed code is read-only, so keep `vnflight.json` in a folder of your own and select it with `--games-dir` on every command (relative paths in the config resolve against that folder; game logs go to its `bridge/logs`):

```sh
mkdir -p ~/vnflight
install -m 644 "$(nix build --no-link --print-out-paths github:vnflight/vnflight)/share/vnflight/vnflight.default.json" ~/vnflight/vnflight.json
vnflight --games-dir ~/vnflight games
```

The flake's command sets `VNFLIGHT_COMMAND=vnflight`, so hints in vnflight's replies say `vnflight ...` instead of naming the script. Any other launcher can set this variable the same way.

A game entry uses the plain launch line, with no `handoff`:

```json
"mystic_cafe": { "name": "Mystic Cafe", "launch": "/home/me/renpy-8.5.2-sdk/renpy.sh /home/me/mystic_cafe" }
```

If the game reports that no OpenGL renderer could start, the flake's nixpkgs is older than your system's graphics drivers; run it with your own nixpkgs, for example `nix run --override-input nixpkgs nixpkgs github:vnflight/vnflight -- ...`.

Without the flake, run `dist/vnflight.py` with a Python from `nix shell nixpkgs#python3` and start the SDK through `steam-run`. `steam-run` wraps the SDK in bubblewrap with `--die-with-parent`, so launch through a script whose process outlives the CLI and forwards signals:

```sh
#!/bin/sh
steam-run "$SDK/renpy.sh" "$@" & child=$!
trap 'kill "$child"' TERM INT
wait "$child"
```

Point `launch` at that script (`"launch": "/home/me/run-renpy.sh /home/me/mystic_cafe"`) and add `"handoff": "environment"` to the game entry, since the script is not the game's own executable.

## CLI outcomes and input confirmation

`input Arthur` waits for the game to confirm the input and runs the adapter's
confirmation hook. Add `--wait` to also wait for the next story interaction.

CLI exit codes are 0 for completed or accepted/pending, 1 for refused/failed,
2 for invalid command-line usage, and 3 for an unconfirmed outcome. An accepted
pending result is not a completion: check `action_outcome` in JSON output.
Exit 1 does not promise that no side effects occurred. For example, a callback
may change game state and then fail; check `action_outcome` (and the warning or
error beside it) before repeating it. If execution was observed but the terminal result is missing,
the outcome is unconfirmed (3), even if an error is present. A definitive failed
receipt instead reports failed (1).
When a command ran but the CLI could not save its continuation afterwards (a
storage error, or a `stop` of the slot meanwhile), the command's own result is
printed as usual, a stderr note says the command ran and why the checkpoint was
not saved, and the exit code is 1: the action still happened; read `state`
before the next input.
After an uncertain act, observe its existing identity with
`wait --action-nonce NONCE`; do not submit a new act to discover whether the first ran.

## Folded sections in replies

Every act, wait and state reply ends with the current screen, grouped under
`--- HEADER ---` sections. A section can be closed in those replies:

```text
--- MORNING CATEGORIES (closed) ---
13 items, selected: Weapons
```

The second line is the game's information (item count and selection). How
to see and change folded sections is described once, in the `sections` tool's
description (MCP) and `sections --help` (CLI), not in each reply.

Every section starts open unless the game's adapter starts it closed.
`sections(show="MORNING CATEGORIES")` (CLI `sections show "MORNING CATEGORIES"`)
shows its rows and numbers without clicking anything; the section stays
closed, and those numbers work on the next act. `sections(open=...)` and
`sections(close=...)` (CLI `sections open`, `sections close`) set which
sections later replies fold; `open` also shows the rows. The header's name
is enough, without its parenthetical hint. The choice lasts for the session.
`act` never reads sections: `act(target="LIST")` clicks a control labelled
"List". A closed section that changed since you last saw it is shown in full,
marked `(closed; changed)`. Numbers are counted as if every section were open,
so the visible numbers can skip. A number in a closed section is refused with a
pointer to `sections`; an exact label works directly. Act, wait and state
replies fold alike; story and choice menus never fold, and some sections, such
as travel, are never closed.

## Game information: the info tool

`state` shows the current screen and its choices, with the game's one-line
status when its adapter provides one (the line act and wait replies end
with). While a choice menu owns the turn, state lists the menu as `wait`
does; the screen's other buttons are shown with `sections(show=...)`. Everything else the game
shows outside the current screen, its stats, inventory and any blocks the
game's adapter adds, is read with `info` (MCP `info()`, CLI `info`):

```text
--- STATUS ---
Day 3 | Location: Mossy Hamlet | 1h before dusk | Scholar, HP 3/4
--- STATS ---
Items held: 12
--- STATS/Character ---
HP: 3 (good - reasonably healthy)
Coins: 12
--- STATS/Skills (closed) ---
24 entries
--- INVENTORY (12) ---
• Rope
• Rations x3
```

`info()` lists every block; a block the adapter starts closed shows its
header and one count line; a block with nothing to show is left out.
`info(node="STATS")` (CLI `info STATS`) returns one block in full, with the
blocks inside it. A block is named only as its header reads, with or
without a trailing parenthetical, or by its path (`STATS/Skills`); a bare
child name works when no other block uses it. A game that labels its
inventory "EVIDENCE LOG" has `info(node="EVIDENCE LOG")`, not INVENTORY.
Case and spacing do not matter. An unknown name is refused with the list of
blocks, a shared one with their full paths.

`info` only reads: it clicks nothing, numbers nothing and changes no fold
preference. It is refused at the title screen and while story you have not
read is waiting (`wait()` first), so the stats never run ahead of the story
that changed them. The INFO button section in replies (character sheet or
journal openers) is a group of screen buttons, not this tool.

## Keys, sliders and drags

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

## Experimental automatic visuals

`see_visuals` is a boolean setting, **false by default**. Put `"see_visuals": true`
in the timing profile applied to a game to opt in. For a running session, the
operator can also use `python dist/vnflight.py set see_visuals true`. Turn it off
with `false`. Leave `screenshot_enabled` on and `screenshot_on` at `both`.

Within an enabled profile, three boolean settings select the automatic captures.

| Setting | Default | When it produces images |
| --- | --- | --- |
| `visual_scenes` | true | Scene and pose changes observed by the shim, including explicit presentation changes. |
| `visual_screens` | true | Selected screens such as maps and terminals. With scenes also enabled, a settled overlay may follow the scene image. |
| `visual_motion` | false | Permits frames from an explicitly armed experimental motion recorder. The standard shim alone does not start a recorder. |

Each image contains the rendered game window, including visible background motion and dialogue.
A background and a character can animate in the same image. The probe tracks
rendered transforms but does not identify which one belongs to the character.
There is currently no automatic background-loop filter.

When enabled, MCP act/wait and other screen-returning tools include captured
images automatically in their existing replies. No separate screenshot or history
call is needed. Disabled sessions do not fetch image history. The ordinary
screenshot tool remains an on-demand current screenshot. CLI text output does not
embed images.

In text replies, frames appear after their associated narration, in capture
order, without capture-status chatter. The capture records the last published
story occurrence in the same timeline; repeated identical lines remain distinct.
A frame associated with story delivered in an earlier reply precedes the new
story. If its occurrence cannot be placed in the rendered reply, the frame stays
at the end rather than guessing. JSON stays intact with images after it; debug
output also adds timing, dialogue/timeline context and capture-loss details.
These are historical observations; the controls in the normal tool result
remain the actionable screen. Images arrive when the call finishes, not as live
updates during a running call.

Automatic replies now include all eligible event captures that fit the reply
budget, in narration/capture order. This does not capture every animation frame.
Visuals remain off by default. These operator environment settings are read by
the bridge when a slot first uses visual history; restart it after changing them.
Malformed visual settings leave images-off slots usable and report an error on
a visual-history read. MCP assembly uses the bridge's reply budget; MCP processes
do not read these settings:

| Setting | Default | Purpose |
| --- | --- | --- |
| `VNFLIGHT_VISUAL_BUFFER_BYTES` | `1536 MiB` | Retained PNG bytes and conservative frame-metadata accounting, per game slot. |
| `VNFLIGHT_VISUAL_REPLY_BYTES` | `16 MiB` | Automatic image response budget, also enforced at MCP assembly including text and image provenance. Text is never removed to fit images. Explicit screenshots are separate. |
| `VNFLIGHT_VISUAL_REPLY_IMAGES` | `all` | All eligible frames; a positive integer selects a sampled reply instead. |

Byte sizes accept bytes, KiB/MiB/GiB or decimal KB/MB/GB, for example `1.5 GiB`.
The buffer fills on demand; there is no 64-frame retention limit. It retains PNG
bytes, not base64 twins or raw pixels. The bridge recompresses each history
frame once on arrival (lossless deflate; the pixels are unchanged), because engines
write uncompressed PNG.
There is no additional hot cache. The reply byte allowance is configurable, not a guarantee about any particular
MCP client's transport limit. Set it below that client's limit, leaving room for
the conversation's earlier images and text: a per-reply budget does not bound a
later model request containing the whole conversation. MCP assembly
reserves space for action text and provenance before including image bytes;
image omissions never remove the action text. Oversized text alone is outside
this image budget. The allowance is not a process-RSS cap: active
response encoding, the ordinary latest screenshot and other bridge state use
additional memory. Each game slot has its own allowance.

Sampling prioritizes selected maps and terminals, then recent scenes; without
selected views it spreads samples across the interval. If the reply byte limit
is reached, the oldest frames go first and the rest wait for a later reply, in
capture order; the byte limit never discards a frame. A single frame larger than
the reply budget (at the bridge or at MCP assembly) is sent on its own. Frames awaiting their narration or screen anchor can arrive
later. A capture anchored to an earlier delivered observation precedes the current
call's receipt, including load, rewind and back receipts. An unmatched frame expires after 8192 newer captures, matching the bounded
anchor-coverage window. It is omitted, never released ahead of unread narration.
This prevents an abandoned anchor from blocking every later image; expiry is
reported in debug metadata. A frame counts as delivered only once the reader's
next read acknowledges the reply that carried it; a reply MCP shortened or a
read that failed leaves its frames readable. When the game closes, its slot
drops the acknowledged frames and keeps the newest unacknowledged frames that fit
one reply, so ending pictures arrive
with the final narration; frames that do not fit that reply are not delivered.
After closure, each read releases the frames it acknowledges.
Explicit history reads remain
paged at one to eight frames. Animation clips are separate future work;
`see_visuals` remains boolean.

The automatic image cursor and recent narration anchors are checkpointed beside
the MCP session envelope (`.visual.json`). Normal MCP restarts continue after
that cursor instead of replaying retained images. The checkpoint is scoped to
the agent session and game reservation; it contains no image data or credentials.
A load still delivers newly captured frames, and a replaced visual history
starts a fresh cursor. A newly attached reader starts at the current image-history
end alongside its current narration position, so old opening pictures are not
replayed as new observations. This records reply assembly, not transport acknowledgement, so a crash
while sending a reply does not guarantee its images will be delivered again.

Before each image-bearing tool call, the reader records the bridge's current
image sequence. A picture already present then may precede the new action's
receipt; an old dialogue anchor alone does not establish that ordering. Pictures
whose narration is in the current reply stay with that narration. A delayed
picture from an older game timeline without an ordering proof is labelled as
historical. Map readiness polls send only the cursor and view identity; image
bytes and narration coverage are requested once after the bounded wait.

MCP narration has a separate reading checkpoint (`.reader.json` beside the session
envelope), only when images are enabled. Images-off sessions keep the normal
current-state attach behavior. Turning visuals off removes existing visual and reading
checkpoints; turning them back on starts visual delivery at the current point.
A running game whose state omits the setting (an older shim) has images off. An
absent setting during a load is unknown, not disabled: with a reading checkpoint,
attachment on restart waits for a definite setting before consuming narration;
without one, it is the normal attach. An ended archive cannot
publish another setting, so it restores a validated existing reading checkpoint
or uses ordinary terminal attachment if none exists.
Session retirement also removes these checkpoints and their idle locks. Reconnecting the same agent to the
same reservation continues from its previous reading position, including unread
buffered rows, instead of skipping to the current menu. Load/reset handling still
discards abandoned story and retains lifecycle history. Readiness probes do not
advance either checkpoint. Reading checkpoints contain buffered output and delivery
records, not credentials or commands to replay. Like image delivery, this records
reply assembly rather than acknowledgement by the agent. An unreadable reading
checkpoint reports a warning and uses a fresh current-state attach; it does not
replay the entire retained transcript. The agent's next read starts with one note
that its reading position could not be restored and earlier unread lines may have
been skipped (`transcript()` shows them).

Automatic image delivery starts with an initial rendered view, then captures show,
scene and hide operations (including background and character changes). Ordinary
interaction refreshes still update the screenshot/stream, but do not add agent
images merely because dialogue is typing, focus moves or HUD counters change.
A restored timeline gets a new initial view. Capture happens after rendering;
multiple operations before one draw coalesce. Visual-operation captures bypass
the normal one-second interval so two changes during one say can survive.
Identical pixels in the same timeline are suppressed, even across dialogue lines.
The images include the game's UI; no asset files or game source are inspected.
During a native `with` transition pause the visual request waits for the next
non-transition draw, avoiding its opening old-scene frame. Ordinary stream
snapshots continue. Nonblocking transitions and ATL animations are not yet
detected as settled.

An adapter can call `_vnf_request_visual_capture()` once when a meaningful custom
presentation changes, such as a terminal output burst completing or a dramatic
text screen appearing. This schedules a capture after the next draw, coalesces
repeated requests before that draw, and does nothing when `see_visuals` is false.
Call it on a change, not on every scrape or timer tick. It respects
`screenshot_enabled` and requires `screenshot_on` to be `interaction`,
`scene_change` or `both`. It never hides UI or advances the game. This experimental
hook does not detect animation completion.

On the experimental visual-policy branch, adapters may select maps, terminals
and useful panels through `_vnf_register_visual_screen`. Registered modal content
overlays are also selected. One opening normally yields one representative frame;
an explicit two-stage policy permits two. A quiet interval or reveal evidence
improves readability, with a two-second bound; text updates do not create new
captures. A new map or panel gets at most 2.25 seconds of reply time for its
scheduled redraw; other selected views get 250 ms, all within the existing call
deadline. Readiness polls fetch metadata only; image bytes are fetched once and
encoded outside the game-event lock. Text and controls still return without an image
if it is not ready. Selected screen images follow the published screen observation.
For a passive terminal with no controls of its own, a captured image can also
follow delivery of every text row visible in that capture. This keeps an
intermediate frame usable after the terminal changes or closes. Coverage is tied
to the bridge instance and original row occurrences, survives reader restarts,
and counts only rows in delivered responses. Private reads do not release images.
The frame is placed after its text where the response's rendering metadata allows
it; screens with controls still require the matching screen observation.
This does not capture more frames or turn every terminal update into an image.

Each frame has a process/source identity, capture sequence, process-monotonic
`captured_at`, `timeline_serial`, and a `say_serial` when a drawn say owns the
interaction. Say serials group captures; they are not transcript row IDs.
Do not compare clocks between sources or treat the interval between two captures
as an animation's duration. Loads and rollbacks remain distinguishable by timeline.
Transitions, ATL animation, video and changes inside screen widgets are not sampled
continuously. This is a history of event-triggered observations, not a complete
recording or a claim that the first captured transition frame is its final frame.

`screenshot_size` (a profile setting, 640x360 by default) is a maximum: each frame keeps
the game window's aspect ratio inside it and is never enlarged, so a box larger than the
window gives full-size frames, as `null` does. A frame with
more pixels than one capture can carry to the bridge (about 5.7 million) is scaled down to fit.

Storage is memory-only and bounded: the shim queue holds encoded image data up to
`screenshot_outbox_mb` (a profile setting, 512 MiB by default; bytes only, no frame count);
when it is full, older automatic frames are dropped first, never the newest or a requested one;
the bridge uses the per-slot byte allowance above (1536 MiB
by default). A frame above
8 MiB after recompression becomes a loss marker. Transport sequence gaps, retention gaps and history
resets are explicit. Transport loss is detected when a later capture arrives;
a lost final capture cannot be detected from this channel alone. Reset and
bridge restart discard retained frames; reservation closure keeps at most one
reply of unacknowledged frames (see above). Pausing capture
does not establish that the last image stayed visible during the pause.

The bridge's internal history cursor is independent of story delivery. A future
public history interface can support image inclusion and image-only filtering;
the screenshot tool does not expose history parameters yet.

Animation sampling is a later layer. It should add clip identity, sampled frames,
observed start/end times and evidence of repetition to this timeline. Playback
duration and visibility duration (including viewer reading time) must remain
separate. An observed repeat must not be presented as proof of an endless loop.
Adapter hints may help identify decorative animation, but generic capture comes first.
A future client could deliver incremental text/image observations between agent
turns. Interrupting that observation stream must not imply cancellation of a
previously accepted game action.

Automatic visuals have synthetic buffer/render/transport/delivery tests and short live
MCP checks on Mystic Cafe and Echoes (Ren'Py 8.5.2). The narrowed scene-change rule
was checked on Mystic Cafe. These are smoke checks, not a cross-engine gate or a
long multi-agent run; animation coverage and context cost still need broader measurement.

### Image handoff folder

Some MCP clients truncate image data in their own event logs even when the
whole image reached the model. A tool that reads those logs can set
`VNFLIGHT_VISUAL_HANDOFF_DIR` for the MCP process: MCP then stages each
delivered PNG (up to 2 MiB) in that folder under its SHA-256 name and attaches
the hash as image metadata (`_meta["vnflight/image"].sha256`), so the reader can
recover the exact frame. The hash is attached even when staging fails, and
staging never changes the agent's result. `VNFLIGHT_VISUAL_HANDOFF_BYTES`
(default `1 GiB`, same byte units as above) caps the folder; images beyond it are
not staged. MCP removes its own hash-named files older than 24 hours when it
rescans the folder (at most hourly).
