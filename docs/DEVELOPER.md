# Developer guide

Code-wise, the project is split into two pieces: `vnflight.rpy`, the shim that runs inside the Ren'Py game, and `vnflight.py`, the Python side that runs the bridge and one of the clients that talk to it, a CLI or an MCP server.

## Architecture

```text
    Game (Ren'Py)            Bridge (HTTP, localhost:8385)         Clients

    vnflight.rpy     <--->   vnflight.py bridge            <--->   vnflight.py <verb>   (CLI)
  + vnf_*.rpy mods           (one slot per running game)           vnflight.py mcp      (MCP server)
                                                                   your own client
```

- **Shim.** Installed into `game/`, it hooks Ren'Py's say, menu, input and screen machinery and pushes events to the bridge: `dialogue`, `narration`, `nvl_show` / `nvl_clear`, `choice_request`, `input_request`, `screen_content`, `stats_update`, `inventory_update`, `progress_change`, the lifecycle facts `game_started` / `game_resumed` / `left_to_title` / `process_exiting`, the `ending` event (`basis: inferred | adapter`), `context` (main menu vs in game), `renpy_exception`, and `command_result` for every command it executes. It polls the bridge for commands on a background thread and runs them on the main thread from a screen timer.
- **Bridge.** A stateful HTTP server. It keeps the transcript, the current pending request (the menu or input the game is waiting on), the latest stats/inventory/progress, and per-slot command queues. Clients read events from a cursor and submit commands with a nonce; the bridge matches the shim's `command_result` back to the nonce. A bridge can host several games at once, one **slot** each; slots are addressed by id or game_id and provisioned through the launcher.
- **Clients.** The CLI and the MCP server are thin: both call the same handlers, which turn "act on choice 2" into a command, wait for the result, settle on the next story state, and format it. A refusal from the shim (`rollback_disabled_by_game`, `nothing_to_close`, a stale surface) travels back unchanged.

The protocol version is defined by `SHIM_PROTOCOL_VERSION` in `src/vnflight/shim_schema.py`, mirrored as `_VNFLIGHT_SHIM_PROTOCOL_VERSION` in the shim. Every shim request carries it in the `X-VNFlight-Shim-Protocol` header, and the bridge rejects a mismatch outright: HTTP 409 with `reason: shim_protocol_mismatch`, the expected and received numbers, and the remediation (`install-shim`, then restart the game and the bridge). Nothing is merely warned about; a stale shim never gets to talk.

## The generated build

`dist/vnflight.py`, `dist/_vnflight_runtime.py`, and root `vnflight.rpy` are
**build artifacts**: `src/vnflight/` is bundled into `dist/`, and `src/shim/`
(plus shared target matching from `src/vnflight/target_matching.py`) is
assembled into `vnflight.rpy` by

```bash
python build_vnflight.py
```

Never edit generated files by hand; edit `src/vnflight/` or `src/shim/` and
rebuild. Useful builder options:

- `python build_vnflight.py --check` — read-only check that `vnflight.rpy` and `dist/` are up to date (exits non-zero if stale).
- `python build_vnflight.py --shim-only` — rebuild only root `vnflight.rpy` from `src/shim/` and `src/vnflight/target_matching.py`.
- `python build_vnflight.py --locate-shim-line <LINE>` — map a 1-based line number from a `vnflight.rpy` traceback back to its `src/shim/` or `src/vnflight/target_matching.py` source line.
- `git blame -w -C -C -C src/shim/<slice>.py` — follow commit history across the column-0 shim extraction.

The small entry point verifies the runtime's SHA-256 and imports it from the
same directory. Python caches the runtime in `__pycache__`, avoiding compilation
of the full package on every CLI call. The cache uses checked source hashes;
timestamp-only caches are replaced, so same-size edits cannot load old code.
`-B` and read-only directories work without creating a cache. Flat split releases
contain `vnflight.py`, `_vnflight_runtime.py`, `vnflight.rpy` and
`vnflight.default.json`. Export both Python files together: the entry point's
hash check means an old entry point cannot silently import a newer runtime.
Without a cache, the split loader must compile its runtime on each call;
users who deliberately disable caching may prefer the standalone build below.

For a standalone build with no runtime companion, generate the same combined
body directly as the entry point together with a matching shim copy:

```bash
python build_vnflight.py --single-file --output release/vnflight.py --shim-output release/vnflight.rpy
```

Package `release/vnflight.py` with `release/vnflight.rpy` and
`vnflight.default.json`: three files instead of the split build's four. The
standalone script compiles on each CLI invocation; the split build is faster
for repeated calls. Both formats use the same generated product code, and
artifact smoke tests exercise both. The default build continues to use the
split format. Use a separate output directory for standalone exports; the
builder does not remove existing companion files.

The client-side rules for which story rows an action owns (observed, held, claimed, recorded, acknowledged) and their invariants are documented in the module docstring of `src/vnflight/delivery_ownership.py`, next to the code that enforces them.

Bridge action leases, admission holds, render-observation waits and quiet periods
use process-local monotonic time. Those clock values are excluded from journal
snapshots and replies. Recovery starts fresh bounded waits for applied actions;
downtime and clock corrections do not establish a quiet or observed outcome.
Public `accepted_at`, `applied_at` and event timestamps remain epoch timestamps.
The bridge also measures storage-failure age and registration-diagnostic retention
with monotonic time. Incoming decision and registration retry expiries are epoch
values, converted once to elapsed deadlines at admission. Replaying the same
identity does not extend its deadline; a dispatched act retains outcome lookup
even after that deadline. A recovered decision must still satisfy its original
instance and timeline binding.

Modules under `src/vnflight/`:

- `bridge.py` (`slot_manager.py`, `bridge_http.py`, `slot_transactions.py`, `slot_admission.py`, `slot_ingest.py`): the HTTP server, game state, slots, transcript and command journal.
- `handlers.py` (`read_handlers.py`, `wait_handlers.py`, `act_binding_handlers.py`, `act_settle_handlers.py`, `act_handlers.py`, `lifecycle_handlers.py`, `navigation_handlers.py`, `wait_reconcile.py`): shared gameplay handlers and tool dispatch facade. CLI wait, state, actions, input, save/load, profiles, and command receipts use these handlers. CLI adapters own argument parsing, process lifetime, output, and durable session checkpoints; discovery, installation, and read-only diagnostics still use library helpers directly.
- `cli.py` (`cli_install.py`, `cli_parser.py`): argument parsing, installation commands, and text/JSON rendering for every verb.
- `mcp.py`: the MCP server; a tool table with capabilities that maps onto `handlers.py`.
- `client.py` (`client_decisions.py`): the Python client for the bridge (cursor, polling, command submission, slot attachment).
- `lib.py` (`launch_lock.py`, `client_state.py`, `game_discovery.py`): config loading, game discovery, launching, shim installation, persistent CLI state, and public re-export facade.
- `format.py` (`format_primitives.py`, `interaction_format.py`, `surface_format.py`, `wait_format.py`, `state_format.py`, `event_format.py`): turns bridge events and pending requests into the text an agent reads.
- `presentation_lane.py`: serialises presentation-changing commands and applies their deadlines.
- `act_settle.py`: the pure policy that decides when an act has "settled" and what to report.
- `overlay_presentation.py`, `overlay_ledger.py`: what an overlay screen has shown and what is new.
- `action_surface.py`: the projection of choices and buttons into one numbered action list.
- `settle.py`, `lifecycle.py`, `presentation.py`, `overlay.py`, `save_scan.py`, `shim_schema.py`: settle helpers, launch lifecycle, presentation state, the save scanner, and the shim event schema.

### Building your own client

`handlers.py` is the API. A handler takes a `HandlerContext` (wrapping a `BridgeClient`) and a parameter dict, and returns a plain dict. `handle_tool(ctx, name, params)` dispatches by tool name. The stock MCP server is a loop that exposes `_TOOLS` and calls `handle_tool`; a custom server, or an integration that wants to delay or annotate an agent's turns, wraps the same calls and renders the dicts its own way.

Integrations provision a launcher and reservation before spawning a game, using the role-specific routes in [PROTOCOL.md](PROTOCOL.md). Construct `BridgeClient` with a typed `Credential`, or open a provisioned session through `session_runtime.open_session`. Do not recover tokens from the shared cursor file or put secrets in argv. A multi-game launcher uses the same provisioning flow as other consumers; it cannot poll slot routes with its admin credential.

Process adoption rests on two proofs taken at registration. The launcher mints one reservation identity (`game_launch_id`) and a shim secret per launch; `build_child_env` passes both as `VNFLIGHT_LAUNCH_ID` and `VNFLIGHT_SHIM_TOKEN` (a store launch writes them to `game/vnflight_launch.json` instead). The shim sends `launch_id` and its own `game_pid` in `POST /slots/assign`. `ReservationAuthority.claim` accepts it only with that reservation's shim secret: this proves the launch. The secret does not prove the process, so `SlotManager.claim_registration` captures the reported PID's identity and then asks the operating system whether that PID holds the registering connection (`process_ownership.tcp_connection_owned_by`, Windows and Linux; anything else fails closed). Only then does the reservation reply carry `process_verified: true`, and `launch_execution.registered_plan_process` adopts no other registration. The executable's folder plays no part, so wrappers anywhere on disk work. The captured start time must precede the registration, and stop compares it again before any signal, so a reused PID never matches. The plan's `census_scopes` remain, for claim recovery only. A game that never registers is still this launch's when its launcher started it: a Ren'Py 6.99 `renpy.exe` starts the engine as its child and exits. The launch holds the launcher's spawn handle for its whole wait, so the launcher's PID names no other process; `process_ownership.capture_launched_children` records the exact identity of each process whose parent is that PID and that started after it (`launched_children` on the reservation), and stop ends them through the same identity check. They are recorded when the launcher is first seen exited, when the wait ends without registration, and before the launch gives up on a registration (a refused shim, a failed receipt). A stop that ends an unregistered launch whose launcher still runs records and ends what that launcher started as well: it holds no spawn handle, so the launcher must still be alive after the process census was read (`capture_launched_children(handle_held=False)`). On Windows stop then holds a handle to the launcher while ending it and reads its children once more (`process_ownership.held_owned_process`): an engine started between the first census and the launcher's end is ended too. POSIX offers no such hold for a process another client started, so there that window remains (a Ren'Py `renpy.sh` launcher replaces itself with the engine rather than starting a child). While a recorded child is not proven gone, the launch never concludes that the game exited before registering: the installation census may not look where a wrapper started its engine. Nothing is matched by name or folder. In the test suite the test process may register on behalf of a game it simulates, but only over a connection the operating system confirms it holds; tests marked `real_connection_owner` get the production check unchanged.

Independent HTTP servers own separate slot tables and bridge identities. The authentication tests exercise real HTTP; process-cleanup tests verify which actual subprocesses survive.

## Writing a mod

A mod is a Ren'Py file that runs at `init -989`, one step after the shim's `init -990`, so every registration function exists. It must be valid on Ren'Py 7 (Python 2): no f-strings, no keyword-only arguments, `.format()` for strings. It is installed by `install-shim` under a `vnf_*.rpy` target name configured in `vnflight.json`.

The generic scrape publishes a shown screen's buttons, but its text only for awaited (called), modal and registered overlay screens. Text on any other shown screen (a HUD stat line, a non-modal panel a ToggleScreen opened, a countdown caption) reaches the agent only with `vnf_player.scrape_screens = True`, which is off by default; set it in the adapter when the game puts story or decision text there, or register the screen as an overlay.

```renpy
init -989 python:
    # Expose stats/inventory the generic scrape cannot see. The info tool
    # shows them; a change is reported in wait and act replies. "_summary"
    # is the one-line status replies end with.
    def _vnf_get_inventory_stats():
        inventory = [{"name": it.name, "quantity": it.count} for it in renpy.store.inventory]
        stats = {"hp": renpy.store.hp, "coins": renpy.store.coins,
                 "_summary": "HP {} | Coins {}".format(renpy.store.hp, renpy.store.coins)}
        return inventory, stats
    # Group stats for info(node="STATS/Character"), with display names.
    _vnf_register_info_block("character", "Character", parent="STATS",
                             keys=["hp", "coins"], labels={"hp": "HP", "coins": "Coins"})

    # Rewrite scraped screen data: rename buttons, drop noise.  Each entry
    # is a per-screen dict with "_tag", "texts", "choices" and "buttons".
    # A button dict carries "label", "actions" (action class names),
    # "action_strs" (their repr), "is_disabled", "is_selected" and
    # "is_return". _label_source says where the label came from: "text",
    # "author", "alt", "unlabelled", or with infer_control_labels
    # "action_value", "action_hint" or "image". _locator identifies the
    # widget (see input control transforms). An image-only fallback has _label_source == "image"
    # and a label like "[Image: map.png]"; prefer an action-specific match.
    # Set btn["_decision_point"] = True on a button that commits a decision
    # made by in-place picks (a chooser's confirm button): when its click
    # ends the interaction, rewind(to="choice") can return to that screen.
    def _my_transform(per_screen):
        for scr in per_screen:
            if scr.get("_tag") != "map_screen":
                continue
            for btn in scr.get("buttons", []):
                if (btn.get("_label_source") == "image"
                        and any("map" in s for s in btn.get("action_strs", []))):
                    btn["label"] = "Map"
        return per_screen
    _vnf_add_screen_transform(_my_transform, priority=10)   # lower runs first

    # A panel that replaces the scene: present it as the whole surface.
    _vnf_register_overlay_screen("inventory_screen", modal=True)
    _vnf_set_screen_section_depth("inventory_screen", 2)

    # A game-specific command: `cmd my_travel dest=Creeks`.
    def _my_travel(cmd_name, cmd_args):
        dest = (cmd_args or {}).get("dest")
        renpy.store.travel_to(dest)
        return {"success": True, "message": "Travelling to {}".format(dest)}
    _vnf_add_command_handler("my_travel", _my_travel, causal_boundary=True)

    # Progress: nodes the shim marks visited by label or by check().
    _vnf_add_progress_node("ending_good", label="Ending: good", terminal=True, game_terminal=True,
                           check=lambda: getattr(renpy.store, "ending", None) == "good")
```

Registration API (all defined in `vnflight.rpy`):

`_vnf_require_shim_api(required, adapter_name)` checks the shim API an adapter
needs. Call it at
init -989 before registering an adapter, and skip the adapter's initialization
when it returns `False`. It refuses an unsupported requirement or a disabled
shim without raising. Diagnostics include the adapter, required and available
versions in `inspect.adapter_api_failures` and the local anomaly log. The install
manifest must declare the same minimum. A runtime mismatch must not prevent the
player's game from starting. This check does not evaluate whether adapter code
is safe; the project vouches only for its own reviewed and tested snapshot.

Ordinary adapter callback errors are contained and recorded in
`inspect.adapter_hook_failures`, even with debug logging disabled. The shim
retains at most 64 distinct hook failures and writes a local diagnostic on the
first occurrence of each. That record identifies the callback and error type;
it does not include callback arguments. Native Ren'Py control-flow exceptions
still propagate. Adapter settings and failure records belong to the current
shim initialization and are cleared on developer reload or `utter_restart()`.

Adapters observe the shim through the helpers below, never its private names. The complete callable, override and read-only name contract
is [shim_adapter_api.json](shim_adapter_api.json). The paired adapter test checks
direct names, attribute access and indirect lookups against it. Mentioning an
internal name elsewhere in this document does not make it public.

- `_vnf_register_periodic(callback, interval)` registers an engine-thread
  observer at a finite non-negative interval in seconds. Ordinary errors are
  contained; native control transfers propagate. It does not authorize store
  writes or running a game's action from an observer.
- `_vnf_include_screen(screen_tag)` includes a normally omitted screen in
  dynamic scraping. Register at adapter init; it resets on shim reload and never
  changes input reachability or modal coverage.
- `_vnf_menu_active()` observes whether a menu frame is active.
- `_vnf_pause_autoskip(reason)` adds a reason for the current scrape only. Call
  from a screen transform when a current control or overlay needs attention;
  it neither disables auto-skip permanently nor changes the game's state.
- `_vnf_operator_debug_enabled()` reads the operator-controlled debug marker.
  The remote logging flag cannot grant inventory or stat mutation authority.
- `_vnf_publish_narration(text)` queues an observed notice of at most 8192
  characters, returning whether it was queued. It cannot publish receipts or
  control requests. Never pass secrets or text the player has not seen.
- `_VNF_NATIVE_DICT_TYPE`, `_VNF_NATIVE_LIST_TYPE` and `_VNF_NATIVE_SET_TYPE`
  construct transient containers outside Ren'Py rollback. Use them for adapter
  bookkeeping, never for player state. `_CONTROL_EXCEPTIONS` is the read-only
  tuple of native control transfers: always re-raise these when containing an
  observer's ordinary exceptions. Do not replace any of these values.

Keep the adapter's own progress graph when using it after registration. The
public setter shares the node dictionaries; the private shim registry is not an
adapter interface.

`vnf_player.infer_control_labels` is a boolean, default `False`.
Visible text and author accessibility/tooltip text take precedence in either
mode. Only an explicit `True` enables fallback names from action values, action
identifiers and image filenames. Without text, author text or alt, a bar or drag
takes the label beside it in its own layout (the rule is documented in
`vnflight.rpy` under "Layout-neighbour names"); buttons are never named from their
neighbours, since text beside an icon is as often a heading as its name, so an
adapter names a game's icons. Publication supplies a neutral placeholder when no
name is found; native locators retain the extractor's label, so a published
layout name is matched like an adapter rename.

`_vnf_clock()` serves transient adapter deadlines (monotonic
elapsed seconds on all supported engines, including SDK6). Never save
its values or compare them with epoch timestamps or game time. Scoped multi-frame commands are
described below.

`_vnf_set_timer_description(target, description)` describes a native
Jump/Call timer's label. Both arguments are nonempty strings of at most 512
characters. Register at adapter init; descriptions reset on shim reload. They
describe an outcome and do not change the timer's action or authority.

`_vnf_exempt_screen_timers(screen_tag, reason)` declares that the timers drawn
inside one screen are cosmetic: a clock, an animation or a popup that only
hides itself. Both arguments are nonempty strings of at most 512 characters.
Exempt timers are never held during a decision, never published as a countdown
and never offered a release control; they run on the game's own schedule.
Declare only screens whose timers you verified cannot end or change a decision
(for example: with `timed_choices` set to `real_time`, the decision stays put
while they fire). Every other timer on screen during a decision is still held.
Registrations reset on shim reload. Under the default `auto` policy only timers
whose action can end the decision (Jump/Call/Return), one-shot timers with an
unreadable game callback, and repeating game callbacks whose code names a jump,
call or return are held, so an exemption matters for those and for games run
with `hold`. Any other repeating `Function(...)` poll (a music quantizer) is
background polling under `auto` and needs no exemption.

`_vnf_expect_text_after(target, seconds)` declares a decision surface whose
text comes a moment after its controls: a game that draws the controls in one
interaction and their question in the next. `target` is a screen tag, matched
against the screens of the published decision rows, or a predicate called
with copies of those rows that returns `True` for the surface. `seconds` is
a number above 0 and at most 5. While that surface is the decision and its
interaction shows no text (no dialogue line, no text drawn outside screens,
no awaited screen's text), the shim marks the game state with the hold; an
act or wait that reaches the surface then reads on until the text or any new
story row arrives, for at most `seconds` counted from when the reader first
saw the surface, and never holds the same surface twice. Cost: a reply on a
declared surface can come up to `seconds` later; replies on every other
surface are unchanged. Declare only surfaces you observed arriving ahead of
their text (from logs); register at adapter init. Registrations reset on
shim reload, and a failing predicate is contained and holds nothing.

`vnf_player.timer_start` is `shown` or `observed`. Observed
real-time countdowns start only after the final public response acknowledges
their current scope; duplicate acknowledgments do not restart them.

The `vnf_player.timed_choices` policy (`auto`, `hold` or `real_time`) comes with
a bound control that releases the current decision's native countdown.

Registration failures are nonfatal: registration functions return
`True` on success and `False` for an invalid declaration. Check that result if
another registration depends on it. A rejection keeps the existing registry
and appears in `inspect.adapter_hook_failures` with hook `registration`.
Callback registrations require a callable and, where supplied, a finite numeric
priority. This boundary contains ordinary declaration errors; native engine
control transfers still propagate.

The shim adapter API (`_vnf_shim_api`) is versioned separately from the bridge
wire protocol. Revision 1 includes the `collapse` parameter for button categories,
`_vnf_register_info_block` and `_vnf_expect_text_after`. Increment the revision
when adding a feature an adapter can depend on. Each adapter declares the
minimum revision it needs.

The official adapters also use the following supported observation helpers. Call
them on the engine thread; live widgets, actions and locators are transient and
must never be stored in player saves or sent over the bridge.

| Helper | Contract |
| --- | --- |
| `_vnf_text(value, default=u"")` | Convert a value to Unicode, using the default for `None`. Does not evaluate game expressions. |
| `_vnf_is_mapping(value)` / `_vnf_is_sequence(value)` | Recognize native and engine revertable containers; strings are not sequences here. |
| `_vnf_normalize_quotes(s)` | Normalize typographic quotes for matching. |
| `_vnf_substitute(s)` | Perform engine text substitution at raw-text intake only. Never run it on already displayed text. |
| `_vnf_log(msg)` | Write a local diagnostic. Never pass masked input or credentials. |
| `_vnf_get_focus_screen_name(f)` | Return a focus entry's screen tag, or `None`. |
| `_vnf_get_showing_screens(explicit_list=None, strict=False, input_snapshot=None)` | Return `(tag, root)` pairs across native layers. This is observation, not permission to click a covered screen. Leave the snapshot argument unset unless reusing a current shim snapshot. |
| `_vnf_collect_button_actions(d, result, screen_name, depth=0, include_hidden=False)` | Append `(widget, action, display_label, screen_name)` tuples from the visible tree. Keep `include_hidden=False` for player-facing data. |
| `_vnf_walk_screen(d, data, depth=0, _section_depth=None, _current_section=0, _path=())` | Populate the scrape mapping from a visible displayable tree. The underscore arguments are traversal state; adapters should leave them at their defaults. |
| `_vnf_button_locator(widget, screen_name, root=None, path=None, input_snapshot=None)` | Capture opaque identity from the actual widget and root. A locator is not a cached permission to execute. |
| `_vnf_live_button_action(action, screen_name, locator=None, refusal=None, screen_owner=None, binding_assessment=None, live_widget=None)` | Revalidate a queued action against current native state; return its current action or `None`. Optional output lists receive diagnostics/owner data. Never bypass a refusal. |
| `_vnf_scrape_visible_screens(force=False)` | Publish a current transformed scrape when the engine has drawn it. Returns no scrape; forcing observation does not change input reachability. |
| `_vnf_add_action_transform(fn, priority=50)` | Register a transform of canonical action rows and their context. Preserve row identities; use the promotion API for adapter-enabled choices. |
| `_vnf_add_menu_augmenter(fn, priority=50)` | Register a menu augmenter, before the final presented surface is built. It receives copied row containers. Return a complete valid context to commit; `None`, an invalid result or an ordinary exception keeps the previous context. Engine control transfers propagate. |
| `_vnf_add_alias_provider(fn, priority=50)` | Register additional label aliases for current controls; aliases do not grant reachability. |
| `_vnf_group_by_section(scr, depth=None)` | Group a scraped screen's texts and buttons by their recorded section. |
| `_vnf_native_pending(*kinds)` | Observe whether a queued native operation of a requested kind is pending. |
| `_vnf_register_button_category(name, header, compact=False, collapse="open")` | Register display grouping for adapter-classified buttons. `collapse` sets how act, wait and state replies may fold the section: `"open"` (shown; the reader may close it), `"closed"` (starts closed: replies show its header, item count and selection, and the `sections` tool shows the rows; the reader may open it) or `"never"` (always shown). Registering a built-in category such as `navigation` under its own name sets only its `collapse`. See `DESIGN_TREE_SECTIONS.md`. |
| `_vnf_register_info_block(name, header, parent=None, keys=None, labels=None, collapse="open")` | Group stats into a named block for the `info` tool; metadata only. The values still come from `_vnf_get_inventory_stats()` and stay flat, so change notices are unchanged. `keys` lists the stat keys the block shows, in order; a key no block lists stays in the built-in `STATS` block. A key starting with `_` produces no change notice and is shown only in a block that lists it (a skill table the game shows on its own screen). `labels` maps stat keys to display names. `parent` names the block it sits in (`"STATS"` gives `info(node="STATS/Skills")`); a block with an unknown or circular parent sits at the top level. `collapse="closed"` makes `info()` show only its header and a count line; `info(node=...)` always shows it in full. A `<key>_desc` stat is shown as the note of its `<key>` row. Registering a built-in block (`STATUS`, `STATS`, `INVENTORY`) sets only its header, labels and collapse; `info(node=...)` then names it by that header only (`name` is never shown or matched). Registering a name again replaces its entry and keeps its place. Blocks with the same parent need distinct headers: `info(node=...)` matches a header case-insensitively and also without a trailing parenthetical, so a header that matches a sibling's that way is refused (the adapter error names both). Registration may happen at init or later, for example once a game's own table exists. |
| `_vnf_set_diag_state_vars(names)` | Select local diagnostic store variables; never include secrets or masked input. |
| `_vnf_set_screen_display_name(screen_tag, display_name)` | Give a native screen tag a display name without changing its identity. |
| `_vnf_set_timer_description(target, description)` | Describe a native timer's Jump/Call label without changing its behavior. |
| `_vnf_exempt_screen_timers(screen_tag, reason)` | Declare a screen's timers cosmetic: never held, counted down or released during a decision. |
| `_vnf_expect_text_after(target, seconds)` | Declare a surface (screen tag or row predicate) whose text follows its controls; act and wait read on for that text up to `seconds` (at most 5). See above. |

A menu augmentation context retains `choices`, `value_map`, `next_idx`,
`pre_sets`, `pre_resolve_steps` and `shared`. Every choice has a text `label`;
each enabled non-caption row has a unique positive integer `index` present in
`value_map`. `next_idx` must exceed every key in that map. Setup tables use those
enabled indices: `pre_sets` contains `(field, value)` pairs and
`pre_resolve_steps` contains step mappings. Native return values and action
objects retain their identity; adapters must not mutate them.

Two supported adapter helpers queue native clicks:
`_vnf_queue_native_click(action, label, screen, **identity)` publishes the complete
queued click, and `_vnf_receipt(command, _owner=None, **fields)` constructs its
receipt without adding optional fields. An adapter command or hook that refuses
before anything ran returns `_vnf_refusal(reason, error, **fields)` with a literal
refusal reason from the host's reason table; the result says no game action executed.
Queue identity keys are `nonce` and
`navigation_nonce`; omit them for a child click that owns no separate act receipt.
A button child must also carry `native_locator` captured from its actual widget
and native screen root before queuing; the executor revalidates it and refuses
locatorless or changed targets. An `after_input_text` hook that schedules a child
click (`_vnf_queue_command_click`) keeps its command execution-pending
until the located click executes or refuses. Only a successful terminal click
receipt (`click_executed: true`) yields `auto_confirmed`; a failure yields
`auto_confirm_error`, and a result that is still pending is reported as
`auto_confirm_unconfirmed`. There is no `auto_confirm_queued` field.
Install the matching shim/client and adapter together.
The queue helper does not grant admission, confirm execution, or own running
menu frames. Receipt identity comes from explicit fields or the supplied owner,
never the currently executing command. Adapters should check the shim API
before registering hooks and be installed with the matching shim.

`_vnf_register_label_callback(callback)` preserves the game's
callback and chains adapter callbacks on Ren'Py 6/7, and uses the engine's callback
list on Ren'Py 8. On Ren'Py 6/7 the dispatcher calls the
shim observer, then adapter observers, then the game's original callback.
Ordinary observer errors are contained; an error from the original propagates.

- `_vnf_get_inventory_stats()` → `(inventory, stats)`; override it to expose the game's own data. The `info` tool shows it (STATUS from `_summary`, STATS, INVENTORY headed and named by `_inventory_label` when set, and the blocks `_vnf_register_info_block` declares); wait and act replies report its changes and end with `_summary`; state shows `_summary` as its status line, and shows none without it.
- `_vnf_apply_inventory_changes(changes)` and `_vnf_apply_stats_changes(changes)`
  are the only supported write overrides. They require the operator debug marker
  and adapter domain validation; they are not normal-play capabilities.
- `_vnf_add_screen_transform(fn, priority=50)`: `fn(per_screen_list) -> per_screen_list`, runs on every scrape.
- `_vnf_add_input_control_transform(fn, priority=50)`: `fn(rows) -> rows`, runs on
  every scrape for each screen's input controls (bars, keys, drags), before their
  native action rows are built. Each row is a copy of the published row (`id`,
  `kind`, `label`, `value`, `range`, `destination`, `screen`...) plus a private
  `_locator`. Change `label`, `description`, `tooltip` or `group_description`
  (neighbouring bars sharing one are printed under one heading); set
  `hidden: True` or leave a row out to hide it. Rows must keep their `id`, labels
  must be nonempty strings; an exception or invalid return is recorded in
  `inspect.adapter_hook_failures` (hook `input_control_transform`) and the rows
  stay as the preceding pass left them. Buttons are not input controls: rename
  them in a screen transform.
- `_locator`, on buttons in screen transforms and on input control rows, is a
  mapping that is never published: `screen`, `layer`, `path` (child indices from
  the screen root, as in control ids), `widget_id` (the screen-language `id`, when
  set), `style` (the widget's style name) and, for bars, `value_source` (the value
  provider's `type` plus its `field`, `variable` or `key` and its `owner` —
  `store`, `persistent` or `preferences` — where the engine stores them). Use it
  to recognize a control; variable names stay out of agent text.
- `_vnf_set_overlay_presentation(screen_tag, mode)` selects `modal` or `layered`
  presentation and registers the overlay if necessary.
- `_vnf_register_menu_screen(screen_tag)` declares a menu screen to observe.
- `_vnf_add_event_hook(fn)`, `_vnf_add_menu_hook(fn)` and
  `_vnf_add_anomaly_callback(fn)` register read-only observers. Never change
  native actions, publish receipts or grant execution from these callbacks.

Register custom commands at init -989. Replacements of built-in command handlers
must run after the core registrations at init 999; declaring permitted start
labels at -989 does not replace the built-in `start` handler.

Inventory capture validates the override's list/mapping pair at a shared guard;
an ordinary hook error is logged and yields no inventory or stats for that sample.
Screen transforms must return a list of screen mappings with a text `_tag`.
Omitted `texts`, `choices`, `buttons` and `value_map` containers default to empty;
the first three must be lists, buttons must be mappings, and `value_map` must be
a mapping. An exception or invalid return is logged and the pipeline keeps the
preceding public containers, then runs later transforms. Engine objects, private
metadata and values inside `value_map` retain their identities and must not be
mutated. Engine control-flow exceptions are allowed through these guards.
- `_vnf_register_overlay_screen(screen_tag, blocking=True, retain_generation=False, modal=False)`: treat a screen as an overlay; `modal=True` presents it instead of the covered menu.
  A retained overlay without an explicit generation keeps one text baseline per tag
  until a timeline reset or removal from the retained registry. Closing and reopening
  it does not replay its contents. Supply `_overlay_generation` when replacing the
  panel's logical contents within the same timeline, rather than incrementing it on
  each append.
- `_vnf_set_screen_section_depth(screen_tag, depth)`: split a screen's texts and buttons into sections at that widget depth.
- `_vnf_register_start_labels(labels)`: declare permitted remote start labels locally in the adapter; `start` remains permitted. Labels match exactly, never by substring. Non-declared labels require operator debug mode. All remote start handlers still require the main menu, including adapter replacements.
- `_vnf_add_command_handler(name, fn, causal_boundary=False, capability="remote", adapter=None)`: `fn(cmd_name, cmd_args) -> dict`; the dict becomes the `command_result` (add `success`, `error`, `message`). `causal_boundary=True` says the command supersedes earlier acts. Capabilities are `remote`, `debug-only` (requires the local debug marker), `launch-only` (refuses remote dispatch), `adapter-required` (requires the named adapter hook to replace the core default), and `debug-adapter-required` (requires both the marker and adapter). Core `inventory_modify` and `stats_modify` require both. The remote `debug` logging setting cannot grant this authority. Existing trusted adapter registrations default to `remote`; every core registration declares its capability explicitly.

Custom commands acknowledge their nonce before entering the handler, so nested
interactions can receive subsequent commands without reentering the same handler.
An unexpected exception or native control transfer after entry leaves the effects
unconfirmed unless an existing receipt or native completion owns the result.
Control transfers still propagate unchanged; do not retry an unconfirmed command
with a fresh nonce.

Save isolation is launch-only: `set_save_slot` cannot change it through the command endpoint. `stats_modify` and `inventory_modify` are operator debug tools, unavailable during normal play. Their core default writers refuse writes even with the local debug marker; an adapter must provide an explicit writable domain and validate the whole batch before mutating the store. Unavailable commands are omitted from `custom_commands`. This is an API boundary for remote commands; installed adapter code itself remains trusted.

Text and external auto-advance require an active, displayed say/NVL lifecycle, or an explicitly owned pause. Retained dialogue text and the last interaction type do not authorize ending a transition, movie or custom `ui.interact()` screen. Such screens keep their own timers and actions; explicit `advance` remains subject to interaction ownership.

Automatic advance preserves timed pauses, hard pauses and `_dismiss_pause=False`
when fast-forward is off, including in external mode. Explicit fast-forward uses
the native zero-duration timer and returns `False`; it never fabricates a clicked
pause (`True`). A bare pause still holds under fast-forward while a decision
screen is shown or a rewind landed on it. Manual advance may dismiss an ordinary pause, but still refuses
hard and non-dismissable pauses.
Music-position pauses use the engine's resolved timer where available. SDK6
conservatively waits when its audio clock is unavailable; manual advance remains
available. Nested interactions restore the outer pause's timing policy.

Shim observers installed as engine callbacks use `_vnf_observer_hook`. Cleanup
callbacks may opt into running after disable. `_vnf_wrap_engine_call` guards
before/after observations while calling the original outside the boundary, so
game exceptions and native control flow retain their normal behavior. Diagnostics
cannot raise back into the engine. These are runtime helpers, not adapter APIs.

- `_vnf_set_progress_graph(graph)`: replace the whole progress graph with a mapping
  from node names to node dictionaries. Use this when an adapter builds its graph
  in one pass. Registration copies the outer mapping into the shim's stable
  runtime registry; later additions/removals on the caller's mapping need another
  registration. Node dictionaries remain shared, so their metadata can still be
  filled in after registration. The registry is not saved or rolled back.
- `_vnf_add_progress_node(name, check=None, next_nodes=None, terminal=False, label=None, thread="main", phase=None, game_terminal=False, label_trigger=True)`:
  add or replace one node while preserving other nodes. This is a supported
  convenience API for incremental registration, even though the shipped adapters
  currently use the bulk setter. Replacing a node replaces its whole definition;
  omitted arguments take their defaults rather than preserving earlier fields.
  `next_nodes` becomes the node's `next` list, an omitted label uses the node name,
  and the default thread is `main`. Both APIs populate the same registry and use
  the same progress resolver. A game ending needs both `terminal=True` and
  `game_terminal=True`; `terminal` alone ends only its graph thread. Entering a
  `game_terminal` node (by label, or by its check turning true in gameplay)
  publishes one `ending` event with `basis: "adapter"`; the event is information
  only and retires nothing, so an epilogue continues. Restored progress after a
  load or rollback is a baseline, never a newly reached ending.
- `_vnf_declare_ending_events()`: this adapter supplies ending
  events, so the generic inferred ending is off by default for its game. Call it
  during successful initialization (a manifest entry alone does not count);
  document it with `provides_ending_events: true`. An operator's per-game
  `infer_endings: true | false` overrides both.
- `_vnf_add_progress_checker(fn)`, `_vnf_set_progress_interpreter(fn)`: register
  passive checks and the interpreter for the progress graph behind `progress`.


## Protocol

See [Protocol and continuation contracts](PROTOCOL.md) for launch handoffs, native execution receipts, cursor ownership, load readiness, and transport recovery.

## Native interaction safety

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
disk.

Changes to the shim or decision ownership need the unit tests and a live check
on both Ren'Py 7 and Ren'Py 8; see [Testing](#testing).

## Testing

```bash
pip install -r requirements-dev.txt          # pytest, plus mcp for the MCP tests
python -m pytest tests -q                    # unit tests, about ten minutes
python -m pytest tests/test_build.py -q      # dist/ matches build_vnflight.py output
```

After editing `src/` (`src/vnflight/` or `src/shim/`), run
`python build_vnflight.py` and commit the regenerated `vnflight.rpy` and
`dist/` files (or verify read-only with `python build_vnflight.py --check`);
otherwise `tests/test_build.py` fails.

The shim's unit tests only string-match and stub-execute `vnflight.rpy`; nothing runs it. After any shim change, drive the built CLI against a real game on **both** Ren'Py 7 and Ren'Py 8 (the defects that reach users differ between them): `launch --wait`, `act Start`, `wait`, `back` at the story screen (must refuse), `cmd debug_crash` (needs an empty `game/vnflight_debug.enabled` marker file) then `act Ignore` (the exception screen must render and clear), a panel or overlay if the game has one, and `stop`. Echoes of Tomorrow runs on both engines when you point two config entries at the same project directory with different SDKs.

## Engine gotchas

- **Python 2 syntax in the shim.** Ren'Py 7 runs Python 2; the shim and mods must avoid f-strings and Python-3-only syntax. Lint passes on 7 but some constructs only fail at runtime.
- **Ren'Py 7 cleans the store before `_start` and on every full restart** (main menu, New Game). Any store variable rebound after init reverts to its init value. State written from the shim's poll thread or from callbacks must live in a container created at init and mutated in place, never a bare store variable.
- **Ren'Py 7 modal screens silence timers under them** unconditionally (8.x only when `config.modal_blocks_timer` is set). The engine's exception screen is modal, so a mechanism that relies on a screen timer stops during an error; the shim's periodic pump takes over when its poller stops ticking.
- **`.rpyc` caching.** Ren'Py 7 may keep running a compiled copy of an old shim; clear `game/vnflight.rpyc` and `game/cache/*.rpyb` when a reinstall seems to have no effect.
- **Launcher games.** Steam and GOG start the game themselves, so `VNFLIGHT_ENABLED` is not inherited; install with `--always-on`. Games that share a save folder through the launcher are not isolated per run.


### Remote adapter settings

An adapter can explicitly register its own config field at init, after assigning
its default on `vnf_player`:

```python
vnf_player.example_toggle = True
_vnf_register_setting("example_toggle", "bool", namespace="example")
```

Supported domains are `bool`, finite bounded `int`/`float` (`minimum`, `maximum`),
and string `enum` (`choices`). Names must start with their adapter namespace;
core keys cannot be replaced. Registration is idempotent only for identical domains.
Only registered fields can be changed remotely; callable hooks and credentials
remain local.

Timeline observations, interaction frames, receipt-owned operations and process state
have separate lifetimes in `_vnf_state_lifetimes`. Loads/rollback/start reset only
observations through `_vnf_reset_timeline_state`; pending operations finish through
their existing receipt owners. A menu owns its auto-skip serial, and nested contexts
suspend and restore the outer menu with a fresh request ID.

Custom clients should call `render_tool_result_text` for text presentation or
`strip_internal_result_fields` before publishing structured handler results. Printing
only the raw `text` field can omit controls; dumping internal result fields bypasses
the public response contract.

### Deferred adapter commands

A command spanning multiple frames calls `_vnf_defer_command(command, args, expected_duration=45.0)` once and retains the returned native object. It sends a nonce-bound `execution_pending: true` acknowledgement. Finish through `completion.finish(success=True, **result)` or `completion.finish(success=False, error=message)`. Completion is idempotent and sends the final result with the original nonce. Do not publish a second command result directly. Cancellation must finish the original handle and return a separate result for the cancel command. The duration is a bounded wait hint (up to 300 seconds); it never extends an explicit caller deadline. Pending and final results have distinct outbox keys, so a retrying acknowledgement cannot swallow completion. Clients wait past pending acknowledgements, and the bridge replaces an acknowledgement with exactly one final result. Install the matching core, shim and adapter together.

For an operation that navigates several native controls, pass `scoped=True` to
`_vnf_defer_command`. The handle's `is_current()` checks the original context,
script node, timeline and shim connection. Check it on each observer tick;
finish the operation if it is false. `completion.queue_click(action, label,
screen, native_locator)` schedules one visible native button through the same
revalidation and executor as a normal click. It requires a current scoped
handle and no outstanding step. `completion.step_result` is `None` while queued,
then contains the step's success and execution evidence. A new step clears it.
Steps do not publish separate final command receipts; finish the whole handle
once. Cancellation prevents any still-queued step from executing. The final
receipt preserves evidence of prior clicks or hover effects; it never claims
to undo them. Observers may read game fields, but must not write them directly
or run native actions themselves.

### Adapter choice promotion

An augmenter that proves a disabled native choice becomes valid after setup uses
`row = _vnf_promote_choice(row, [("at", "force")], reason="Force condition verified")`.
Assign its published index and value-map entry as usual. This declaration travels
with the row through filtering and reordering. Ordinary setup values alone do not
override native sensitivity.
Only a row originally marked disabled grants that override. Promoting an enabled
row to reveal it does not bypass a screen's separate sensitivity restriction.

The planner checks the menu owner, modal reachability, and rendered action list
before applying setup. The list must contain exactly the original `ChoiceReturn`
plus known SDK actions that do not return: `SetField`, `SetVariable`, `SetDict`,
their screen/local and toggle variants, `Play`, `Stop`, `Queue`, or `NullAction`.
Execution runs the whole list, including the engine's chosen-history bookkeeping
and attached state writes. Game callbacks, extra returns, missing controls,
changed return values and fixed-rollback restrictions still refuse. Promoted
choices require explicit acts; ordinary single choices may auto-skip these same
known SDK action lists.
For an owned native row omitted by a screen condition, `reveal=True` explicitly
authorizes applying the declared setup and requesting a redraw. The original
native action and menu invocation must survive that redraw. Only then is the
rendered action list validated and executed. An absent row without this grant
still refuses. Setup belongs to the act attempt: successful native execution
commits it; a refusal or execution error restores each field only while it still
holds the value the shim wrote. Later game changes are retained. The failure
receipt names restored fields and fields changed by the game. Restoration marks
the focus snapshot stale and requests a redraw while the attempt still owns the
menu. If another input or a control transfer ends the menu first, setup is kept:
the game already made that choice under the revealed state. The refusal reports
that ending separately. Equal values of different scalar types (such as `True`
and `1`) count as a later change. A changed load/rollback lifetime is reported
as a changed game state, rather than claiming the game wrote a field. Arbitrary setup
button actions are not rolled back and are reported separately. The shim never
substitutes a captured return for a missing widget or repeats setup while waiting.
Setup must name each field once and use immutable scalar values (text, numbers,
booleans or `None`); unsupported setup is refused before any write. Restoration
also requires the original store, rollback log, timeline and owning context.
Cleanup from an abandoned load or rollback cannot write into the restored save.
Custom raw-value menus resolve a unique reachable return on their observed
`call_screen` owner; an unrelated HUD return cannot stand in for a menu row.
Delegated menu rows retain their captured action identity even if labels change.
Plain-value delegated rows require the same value and a raw label that is unique
on both sides after stripping decoration. Interpolation and bracket escapes remain
distinct; labels are not evaluated again. A custom renderer that resolves `[var]`
or adds a prefix before delegating plain-value rows is therefore refused. Captured
actions can still be relabelled. Malformed labels cannot prove a plain-value match.
Renumbered or relabelled plain rows are refused. The identical original
tuple is also identity proof. Every mapping must remain one-to-one.
Raw-value renderers that use only `show_screen` and `ui.interact`, or an early
unwrapped alias, must expose an observed menu owner to support acts. Adapter
promotion requires a rendered `ChoiceReturn`; legacy value-only menus cannot
grant it. Explicit adapter file lists also retain matching manifest API and hash
requirements, including a manifest beside the source or one directory above it.

### Menu augmenter text

An augmenter receives both `raw_ast_items` and `display_ast_items`. The raw rows
keep the AST labels after the game's menu-text filter, before translation,
substitution and markup removal. Display rows are separate dictionaries with
`label` converted by the same intake as the published choices. Other metadata,
including `ast_index`, `condition`, `has_block`, `is_caption` and optional
`item_kwargs`, keeps its original meaning. Treat that metadata as read-only.

Use `display_ast_items` when comparing with a published choice label; do not
translate or strip its label again. Display labels need not be unique: use the
row's `ast_index` for source identity, and refuse ambiguous label matches.
`display_ast_items` is `None` if display conversion could not complete. An empty
list means no AST rows. Python-built menus may have no AST context at all.
Adapters that inspect raw source metadata use `raw_ast_items`.

### Located command clicks

An adapter command that needs one native button click returns
`_vnf_queue_command_click(command, args, action, label, screen, native_locator)`.
The original non-act command must have its own nonce. The helper queues the
located click and returns an `execution_pending` acknowledgement; the executor
then completes that command under the same nonce, including refusals and
timeline cancellation. It does not create or complete an agent act transaction.
`click_executed` and `execution_applied` mean the action was entered, not that
every effect completed. A failed receipt with either true must not be retried as
an unapplied click. A deadline without a terminal receipt remains unconfirmed.
Do not publish a separate success merely because queueing succeeded.


Label history is intentionally story-scoped: `_vnf_label_history` is a bounded tuple of plain label/timestamp pairs created only by enabled callbacks. Main-thread label callbacks replace it, so rollback restores the checkpoint and load restores the saved history. Runtime timeline resets must not clear it. It contains no shim class and remains safe to load after uninstalling the shim. Other runtime containers use native types and do not follow rollback.


### Shim incarnation admission

Registration claims a fresh `shim_instance` for each shim init. Every shim write
carries `_shim_instance`; ordered writes also carry `_source_lane` (`story` or
`screenshot`) and `_source_seq`. Registration of a retired incarnation is refused. A new incarnation must name
the current one in `replaces`; unrelated replacement claims receive
`409 shim_predecessor_mismatch`. The shim sends up to eight locally known
predecessors to cover lost registration replies and intervening failed reloads.
Same-incarnation registration retries preserve admission state.
Only the current incarnation may mutate its slot. Retired writes and already
accepted sequence positions receive an ignored acknowledgement without running
HTTP side effects (including quit/free and reset). Each lane has a high-water mark and a 4,096-position exact-commit window.
Unseen late story positions inside that window are applied; older positions
return `409 expired_shim_position`, never a false duplicate acknowledgement.
Late screenshots are intentionally ignored in favor of the newer frame. Failed effects do not consume a
position. An ordinary reset preserves the incarnation and transport positions;
a reload claims a new incarnation before resetting the story state. Public client
reset uses `{"origin": "client", "request_id": "...", "issued_against": ...}` under the agent slot credential;
it does not claim a shim incarnation or consume a shim sequence position.

A malformed critical payload can still suspend delivery. Retired incarnation IDs are retained for
the reservation lifetime; a new bridge is a new authority and requires registration.

### Experimental automatic visual screen policy

`_vnf_register_visual_screen(screen, kind="panel", stages=1, readiness=None, revision=None, sample_ready=None)` selects a rendered screen when `see_visuals` is enabled. Kinds are `map`, `terminal`, `panel`, and `none`. Register only useful views, not HUDs or tooltips. Explicit declarations override the generic selection of already-registered modal content overlays.

Callbacks receive the transformed public screen row. `readiness` returns `False` for an empty view, `None` for unknown readiness, or `True` for a known ready sample. `revision` may return a short page identity; do not use each line or counter update as a revision. One occurrence normally produces one frame. `stages=2` permits a sample after 2 seconds and a later representative; if the view settles first, it needs only one frame. Terminal readiness requires unchanged scraped content for 1 second, at least two observations, and no detected native text reveal. Its fixed fallback deadline is 10 seconds from eligibility, not extended by each character. Empty or explicitly not-ready views preserve their budget and schedule no capture redraws; a later normal scrape can make them eligible. Other selected views retain a 150 ms content quiet interval and 2 second fallback. A static view retains the 150 ms opportunity; once SDK transform values move, they must remain quiet for 300 ms to count as settled, even with an explicit ready hint. Decorative loops do not cancel the bounded opportunities: a populated view may produce an early sample at 2 seconds and a fallback at its deadline while still moving. These frames remain labelled `sample`, and empty views or explicit `readiness=False` still produce no frame. `settled` describes this observation, not proof that the game will never change the view. An unfinished fallback is labelled `sample`. No rule advances or stops the game; static screens get scheduled redraws.

After a scene/presentation capture, a separate 8-second observation window can add one frame when screen overlays appear or their rendered fade/slide transforms change and then stay quiet for 500 ms. The original scenery frame remains. This observation excludes ordinary say/NVL and quick-menu screens, ignores text changes, and ends on a new timeline, a selected view, or the deadline. If motion or text reveal continues at the deadline after an observed presentation change, one representative frame is taken rather than dropping the follow-up. It is not a claim that the animation or dialogue has completed. It observes at most 512 displayables and does not run game callbacks. This is not general animation capture: shaders, motion outside the observed screen trees, and overlays appearing after the window are not covered.

Screen images carry private view anchors through presentation metadata, separately from action binding. They follow their published screen observation; future anchors remain held within retention. First observation allows at most 2.25 seconds for a scheduled map/panel frame (including its two-second animated fallback), bounded by the tool deadline. Other views retain a 250 ms opportunity; repeat reads do not wait again. Text and controls return even without an image. Selected views receive priority over ordinary scene samples within the existing frame and byte caps. Omitted frames are consumed separately from anchor-held frames, including across reader restart.

`_vnf_finish_visual_view(screen)` is an optional adapter hint immediately before hiding or clearing a terminal, with either one or two ordinary stages. It permits one additional closing sample when content has changed since the ordinary samples. It reads only the last completed draw, with the same screen, surface, timeline and published view anchor; it neither renders nor drains text. Changed or missing provenance skips the sample. This is the last observed frame, not a guarantee of complete text. No pictures are taken on ordinary later text changes.

`sample_ready(row)` returns a boolean and gates only ordinary sampling. It may defer sparse headings without using up the page budget; its waiting time is not part of the capture deadline. It does not promise that typing has finished and cannot override `readiness=False`. Closing samples ignore this density gate so a short but valid page can still be seen. Callbacks run only during normal scraping, never in the draw hook. Pair a pre-clear `_vnf_finish_visual_view(screen)` with a changed `revision` on the next scrape when a screen is reused for a new page. The outgoing pixels must already have been drawn; the hook does not render or advance anything.

For example, an adapter for a terminal-heavy game can take one ordinary sample once the scraped panel contains at least 320 rendered characters, then at most one changed closing sample. This is a density heuristic, not proof of a full or completed exchange. Such a gate measures the raw scrape before canonical text completion and can use the game's own page counter as its revision.

An adapter can select its map, terminal and panel views this way, with one content-gated sample and a closing hint per live page. Animation clips, continuous model streaming and screenshots on every text update are not implemented. The default remains `see_visuals=False`.
