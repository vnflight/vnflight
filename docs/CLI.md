Here is a list of all available commands and their explanation. Global options go before the command: `python dist/vnflight.py [global options] <command> ...` in a clone, `python vnflight.py ...` in a flat release folder; `<command> --help` shows a command's own options.

## Global options

- `--bridge URL`\
  Bridge server URL (default `http://127.0.0.1:8385`).
- `--slot SLOT`\
  Select a slot id, game id or game launch id already provisioned in the selected session. Use `latest:<game_id>` for the newest live reservation for that game in this session. There is no implicit discovery or takeover of another session.
- `--session-file PATH`\
  Use this private credential session, including its bridge binding and owned reservations. MCP needs one when connecting to an existing bridge.
- `--admin-token-file PATH`, `--launcher-token-file PATH`, `--slot-token-file PATH`\
  Explicit role-specific credential JSON files, bound to the selected bridge instance (and reservation for a slot). Secrets never travel in command arguments. An environment slot secret must match the session. Legacy `--token` and `VNFLIGHT_TOKEN` refuse.
- `--admin-override`\
  Explicit audited administrator override for slot reaping; never implicit agent authority.
- `--games-dir DIR`\
  Project root holding `vnflight.json` (default: found next to the code).
- `--json`\
  Structured JSON instead of text, for the play and query commands; setup commands (`install-shim`, `fetch-mods`) always print text. Tool results print exactly as the friendly JSON MCP's `format="json"` returns for that tool; the outcome is its `action_outcome` and the exit code (tools that are not actions, such as `save`, also keep their own `ok`/`success`, as in MCP json).
- `--debug-json`\
  Like `--json`, but tool results keep the full JSON envelope (MCP's `format="debug"`): nonces, fingerprints, the transaction and the nested `wait`.
- `--quiet`\
  Suppress confirmation headers and titles.
- `--no-state`\
  Do not persist the read cursor or any saved continuation (pending input,
  uncertain command envelopes, act nonces), and skip the per-slot CLI lock. Resume
  guarantees do not hold and calls on the same slot may run concurrently; use it
  only for isolated read-only checks.
- `--yes`, `-y`\
  Answer every confirmation prompt with yes (non-interactive mode).
- `--version`\
  Print `vnflight <version>` and exit.

## Setup

The protocol requires matching core/generated artifact and installed shim versions.

The CLI retains displayed controls for the 128 most recently updated slot
continuations. Revisit an older slot with `state` before acting. Expiring this
display cache never removes transcript cursors, undelivered events, or uncertain
operation identities. Interrupted checkpoint files are cleaned up only after
their creating process is proven gone; live or unverified writers and lock
files are retained.
Transport health is shared by CLI and MCP: `retrying` and `degraded` retain
deliveries and retry automatically while pausing new actions; `suspended` needs
explicit recovery. `recover --retry` retries a suspended delivery without replaying
an action; when there is nothing to retry (healthy, automatic retry, or a state
that needs a restart or relaunch) it is refused, says nothing was retried and
exits 1. A definitively rejected story gap stops retrying and leaves a visible
transcript-loss count, including after delivery returns to `healthy`.
An integration that allowlists agent tools must also include `adjust` and `drag`.
After active runs finish, restart the affected operator-owned
game, bridge, MCP and integration processes to load the new installation. The current
shim provides adapter API 1; each adapter manifest declares its minimum required
API. Install paired adapters and the matching shim together.

- `games`\
  List the games in `vnflight.json` and where each one's adapters come from. On an untouched template it exits 0 with a hint to add a game.
- `info <game>`\
  Show the game's spoiler-free briefing.
- `install-shim <game> [--always-on] [--no-mods] [--create-game-dir]`\
  Copy `vnflight.rpy` and the game's adapters into `<game>/game/`. `--always-on` patches the shim for launcher-started games (also set by `"always_on": true` in the config), `--no-mods` installs the core shim only, and a target without a `game/` folder is refused unless `--create-game-dir` is given. Any adapter problem refuses the whole install.
- `fetch-mods [url --sha256 DIGEST] --output DIR`\
  Download a hash-verified adapter snapshot into a new directory. With no URL and no digest it uses the snapshot pinned under `mods_snapshot` in `vnflight.json`, prints it and asks first (`--yes` skips the question); a URL must be HTTPS and come with its trusted manifest digest.
- `launch <game> [--wait] [--timeout S] [--no-auto] [--fast-forward] [--save-slot NAME] [--debug | --no-debug]`\
  Start the bridge and the game, with auto-advance on as for an MCP launch. `--no-auto` leaves auto-advance to the game's profile, for line-by-line play with `advance` (`--auto`, the old opt-in, is still accepted). `--wait` returns once the first menu or choice is up, `--save-slot` isolates the game's saves under a name, `--debug`/`--no-debug` override the game's shim-log setting for this launch. A game whose installed shim no longer matches the source is refused with the fix spelled out.
- `stop <game>` or `stop --slot SLOT`\
  Quit a reservation from the selected session. A refusal from a matching live bridge blocks local force. Offline or ended-reservation cleanup requires that session's verified owned process record; it never uses shared PID state. Bare stop refuses. `stop --bridge-only` stops only an owned, confirmed-empty bridge. After a restart, use the old `--session-file` for old-process cleanup.
- `delegate <game-or-slot> --out-session-file PATH`\
  Operator-only provisioning of a new agent session containing this reservation's secret and binding, without admin, launcher or process-kill ownership. Existing nonempty sessions are not overwritten.
- `prompt <game>`\
  Print a system prompt for an agent that will play this game through the CLI.
- `mcp [--game GAME] [--slot SLOT] [--bridge URL] [--session-file PATH] [--capabilities LIST] [--tools LIST]`\
  Start the MCP server on stdio. `--capabilities` is `play` (default), `lifecycle`, `diagnostic`, `admin` or `all`; `--tools` is an exact allowlist within those. Without a bridge/session, it starts its own private keep-alive bridge. Existing-bridge connections require a provisioned agent session; startup never falls back to a shared bridge.
- `bridge [--host HOST] [--port PORT] [--require-token]`\
  Run a standalone authenticated loopback bridge. Admin credentials are generated privately (or supplied with `VNFLIGHT_ADMIN_TOKEN`), never as argv. `--require-token` is a deprecated no-op; open mode is unavailable. It exits after its last game has been gone for 10 seconds; set `VNFLIGHT_KEEP_ALIVE=1` to keep it running between games.

## Playing

Supported screen key bindings appear after ordinary controls as numbered `Key i`
rows. Use the displayed number with `act`; there is no raw `press` command.
The bounded subset covers unmodified lowercase ASCII letters, digits,
semicolon, named keys such as Enter, Space and Escape, and keymap names such as
`dismiss`, only when native routing is proven. Modifier, key-up and repeat
bindings remain informational, as do other unsupported keys.
Supported gameplay sliders follow keys under SLIDERS and advertise `adjust`.
Supported drag sources and drop targets follow sliders under DRAGS. Inputs listed only under discovery guidance are not operable.

- `wait [--timeout S] [--verbose] [--action-nonce NONCE]`\
  Read the story until something needs an answer: a choice, a text prompt, a screen with real controls, the end of the game, or the timeout. The quick menu alone never ends a wait. With no timeout, quiet periods do not end the command. `--verbose` includes scene and metadata events. JSON emits successive shared-handler objects with `story`, `pending`, and screen fields; use `poll` for raw events, or add `--diag` for diagnostic events alongside the rendered response.
  `--action-nonce` reconciles that existing action. A retained uncertain submission may be retried under the same nonce while its decision is valid; it never creates a new action identity. If the transaction can no longer be resolved, read `state` before deciding what to do next. An unconfirmed outcome exits 3; invalid CLI usage exits 2. Without `--timeout`, a nonce wait lasts at most 60 seconds.
  An MCP `act` or `adjust` retry with the same nonce and original selector reads its retained transaction before resolving the current screen. Keep the original selector and adjustment value unchanged. A changed selector is refused; use `wait(action_nonce=...)` to observe an old action without supplying its target.
- `act <N|label> [--by auto|number|label] [--no-wait] [--timeout S] [--action-nonce N]`\
  Pick a number actually returned by `state`, `wait`, `choices`, or a previous action, or a visible button by label, then read on to the next decision unless `--no-wait`. `--by number` reads the target only as a displayed number and `--by label` only as a label (for controls whose labels are numbers). The default action lifecycle timeout is the call budget less 10 seconds (290 unless `VNFLIGHT_CALL_SECONDS` changes it), the same for `adjust`; without `--timeout`, the story after the click is read for at most 40 seconds before the act hands back (then `wait`); `drag` waits only for its own receipt and defaults to 60 seconds. A target that is not on screen, or an act while a result is still settling, is refused with exit 1 and the reason; nothing is clicked blindly. After a `reservation_busy` refusal, retry with the same target and `--action-nonce`.
- `drag <SOURCE> --to <TARGET> [--by auto|number|label] [--no-wait] [--timeout S] [--action-nonce N]`\
  Drag a listed `drag_source` onto a listed `drop_target` from the same displayed state. Select both by shared number, unique exact label or numbered row `id` (`controls[].id`), not `control_id` or discovery `input_controls[].id`. Target-only rows cannot be clicked with `act`. The receipt distinguishes input delivery, partial movement, native release, computed target and final observed position. It does not claim game acceptance. `target_matched` separately reports whether the engine chose the requested target; a false value warns that the gesture landed elsewhere or on no target. Target/position readback may be unavailable and callback observations may be truncated; check their status fields. A `wait` timeout does not cancel a gesture or prove no effect. A cancelled gesture may leave movement; read state before a new action and use `wait` for an uncertain outcome (the CLI retains the pending nonce; MCP `wait` accepts the original `action_nonce`). Do not submit a new drag while its outcome is uncertain. An exact same-nonce retry keeps both original endpoints and never reinterprets their numbers. No coordinates or arbitrary movement path are accepted. MCP: `drag(source="4", target="5")`.
- `adjust <N|label> <position> [--no-wait] [--timeout S]`\
  Adjust a supported gameplay slider from the latest numbered surface. Use its reported adjustment position and range, not a percentage or an assumed game value. Integer ranges accept whole numbers only; the engine clamps and rounds according to the bar's native rules. The result reports application separately from the observed position after the screen rebuilds. Preference, persistent, volume and unknown targets are read-only. `act` refuses adjustment-only rows. MCP exposes the same operation as `adjust(target="3", value=60)`.
- `input <text> [--wait] [--timeout S]`\
  Answer a text prompt. The command waits for the game's own input result and reports the value the game received (`action_outcome: applied`), after the game's allowed characters and length limit. A screen whose input stays open until its own confirm button reports `screen_open: true`; act on that button next. `--wait` also reads the story that follows.
- `state [--verbose] [--no-stats]`\
  The current footer, stats, inventory and visible buttons; `--verbose` adds screens and actions.
- `choices`\
  Show the current choices again. `--json` returns the decision subset of state:
  `pending`, `buttons`, the exact numbered `controls` table, and applicable guidance.
  State/wait/act JSON uses the same table; numeric acts accept only its displayed numbers.
- `saves [--offset N] [--limit N]`\
  List the current game's physical save slots and display names without loading. The default page has 50 slots; the maximum is 100. Use the returned slot for `load`, including compact hashed slots.
- `save [slot] [--name NAME] [--overwrite]`\
  Save the game. With no slot and no `--name` it is the game's quick save: it writes `quick-1` and moves older quick saves down (the game's `config.quicksave_slots` are kept, the oldest is deleted), so a quick save does not stay in its slot; use `--name` or a slot for one that does. Other existing saves, including same-name saves, are preserved unless `--overwrite` is explicitly supplied. The save folder stays unchanged; launch with `--save-slot` for isolation. Refused at the main menu or during a replay. Names beginning with `auto-` or `quick-` are reserved for the engine.
- `load [slot] [--name NAME] [--wait] [--timeout S]`\
  Load a save by its returned slot or by the name used with `save --name`. Use either slot or `--name`, not both. With neither, load the newest quick save, like the game's Quick Load (it refuses when there is none). A load that does not complete keeps the unread story for the next `wait` instead of discarding it.

## Navigation and extras

- `back [--wait]`\
  Close the current menu or overlay (Escape / Return). Refused, with the reason, when nothing is open, when a choice is live, or when the open screen is a custom called screen whose return value the tool cannot pick for you.
- `back_all [--wait]`\
  Close overlays one after another until the story screen is back; bounded. With nothing open it is a no-op that succeeds ("Closed 0 overlays", exit 0).
- `advance [--wait]`\
  One dialogue step without auto-forward; refused while a menu is active.
- `rewind [--wait]`\
  One step back through Ren'Py rollback; refused on games that disable rollback.
  The restored interaction stays held until you use `advance`, `replay`, answer
  its menu/input, dismiss it in the game, or explicitly enable auto-advance.
  `wait` and `state` leave it held, so reading the restored line cannot undo
  the rewind. The configured auto-advance setting itself stays unchanged.
  A restored called screen or pause releases the hold when its interaction
  finishes; an unrelated HUD click leaves it held. Native roll-forward resumes
  forward play without creating another rewind hold.
- `replay [--wait]`\
  Roll forward again after a rewind.
- `autoplay [--timeout S]`\
  Turn auto-advance on and watch the story unfold.
- `cmd <name> [key=value ...] [--wait] [--command-nonce ID]`\
  Send a raw game command: `next`, `rollback`, `auto_advance_on`, `auto_advance_off`, `skip_toggle`, `save`, `load`, `start`, `quit`, or a command an adapter registers.
- `set [key] [value] [--profile NAME]`\
  Read or set a runtime config key such as `auto_skip_single_choice`; `--profile` applies a timing profile from `vnflight.json`; `--profile default` restores the shim's built-in values for the settings profiles use, keeping launch policy and visual settings.
- `history [--last N | --first N | --all] [--verbose]`\
  Show the recent transcript.
- `screenshot [--output FILE]`\
  Capture the game window to a PNG (default `screenshot.png`).
- `progress [--graph]`\
  Story progress from the game's progress adapter; `--graph` marks visited and unvisited nodes.

## Diagnostics

- `recover [--retry]`\
  Inspect shim delivery status. Busy or lost replies retry automatically, retaining the original source sequence. Four explicit server faults suspend critical delivery and retain the original receipt; a definite rejection suspends it immediately. `--retry` authorizes another bounded attempt at delivering that receipt; it never replays the game action. Permanent payload/protocol rejection requires correcting the installation and restarting. If the bridge itself is unreachable, restore it first.
- `slots [--reap-stale]`\
  List the running games on the bridge; `--reap-stale` frees ended slots and slots whose game process is gone.
- `claims [--release CLAIM_ID] [--abandon-unverified] [--prune-project PRIVATE_ROOT] [--remove-storage PRIVATE_ROOT]`\
  Operator-only inspection and cleanup of launch ownership. `--release` reclaims a proven-dead owner; `--abandon-unverified` asserts that an unidentifiable old launch has stopped and never overrides a known-live owner. `--prune-project` removes generated project inputs while retaining saves. `--remove-storage` permanently deletes a recorded, unclaimed private container, including its checkpoints.
- `poll [--wait S] [--all] [--verbose]`\
  Raw bridge events since the last cursor; `--all` shows the whole retained history instead, followed by anything that arrived after it (`--wait` applies when the history is empty), while the cursor advances as for a plain poll.
- `reset [--bridge]`\
  Reset the CLI's saved cursor and slot state; `--bridge` also resets the bridge.
- `resync`\
  Ask the shim to re-push the active menu (desync recovery).
- `inspect [--focus] [--verify]`\
  Raw screens, focus list and widgets; `--focus` shows only the clickable list, `--verify` cross-checks scraped buttons against it.
- `save-scan <path> [--recursive]`\
  Read-only scan of `.save` files for likely shim-related references, to help assess compatibility before sharing a save or uninstalling the shim. It reports matches without loading the save into Ren'Py or modifying it. It exits 1 when a folder could not be read, since the scan is then incomplete.
