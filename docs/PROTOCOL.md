# Protocol and continuation contracts

The current wire protocol is **1** and the shim adapter API is **1**. Versioned
sections below describe when individual contracts were introduced. Core, shim,
adapters and any integration built on them must be installed as a matching set.

- Launch handshake: native/SDK launches use the environment only. Ordinary store launches write `game/vnflight_launch.json` with the bridge URL, configured game id, separate shim secret, launch id, debug flag and `written_at`. Store openers receive no `VNFLIGHT_*` variables. An environment launch identity takes precedence over another launch file. Unclaimed files expire after 15 minutes; a claim remains tied to its captured process identity. The shim records its claim and registration receipt under the handshake lock. Activation still requires `VNFLIGHT_ENABLED=1` or the `--always-on` patch.
- The shim pushes events as JSON to the bridge, each stamped with a sequence number; clients read with `since=<cursor>`.
- Dialogue and narration carry a `story_id`. A native `extend` adds `extends` referencing the prior story identity and, when the displayed prefix matches, `append_text` containing only the continuation. `text` retains the full displayed line for history and NVL matching. Events remain immutable. A response folds linked occurrences fetched together; after the predecessor has already been delivered it shows only the continuation. Equal wording without an extension link remains a separate occurrence. Pacing counts the verified continuation.
- The bridge replaces lone UTF-16 surrogate halves in incoming JSON strings with U+FFFD before storage. Valid escaped pairs remain intact. Object keys that collide after repair are refused. This keeps subsequent MCP responses and client requests valid UTF-8.
- A command is queued on the bridge with a nonce; the shim fetches it, executes it on the main thread, and pushes `{"type": "command_result", "command": ..., "nonce": ..., "success": ..., ...}`. Handlers wait for the nonce-matched result rather than for submission.
- A `choice_request` carries the menu's items (`full_items` with captions and disabled entries) and an id; acting on a stale id is refused.
- A UI button that enters story flow is reported with `story_entry: true`, which retires the menu it interrupted.
- `renpy_exception` marks the exception screen; it stays "current" until story progress or an observed `exception_screen_closed` transition resolves it, and `state` reports it as an anomaly meanwhile. Clicking Ignore alone is not proof of recovery.

### Presented controls

Every handler inherits the session's output format. An explicit call format
overrides it; MCP `set_format` applies to every tool.
Every MCP tool returns text when the format is text or quiet, friendly JSON when it is json, and the unchanged JSON envelope when it is debug; screenshot returns an image in all formats; listed exceptions: none.

`format` takes `text`, `quiet`, `json` or `debug` (per call, and through
`set_format`; the CLI has `--json` and `--debug-json`). `debug` is the whole
public envelope. For `wait`, debug includes `stop_reason` when the poll records
why it returned (for example `screen_buttons`, `overlay`, `title` or `deadline`).
The reply's `ended_by` also accounts for the story window and the decision
actually presented. `json` is one projection of the envelope for every tool
(`vnflight.result_json.friendly_json_result`):

| Tool | `json` (friendly) | `debug` adds |
|---|---|---|
| act, adjust, drag, input_text | `action_outcome`, `error`, `reason`, `warning`, `retry_guidance`, `label`, operation results (adjust readback, drag phase, returned URLs); the observation under wait/state names (`story`, `pending`, `buttons`, `controls`, `binding_guidance`, `input_controls`, `status`, `stat_changes`, `playback_status`; a pending choice as text shows it: caption rows as its `prompt`, choices and actions numbered with text's `number`); `wait: {issued, ended_by, timed_out}` (`issued: false` for `wait=false` or a refusal; `ended_by` is what the wait loop recorded: `decision`, `story_window`, `idle`, `game_ended`, `interrupted`, `deadline`, `action_pending` or `held_line` (a plain wait() on a line the game holds for a click, auto-advance off), and is left out when nothing recorded it; `timed_out` for `story_window`, `idle`, `deadline`, `action_pending`); `action_nonce`/`request_id` only while the action is pending or unconfirmed | `ok`/`success`, `transaction` and its promoted copies (`action_id`, `slot_id`, `transaction_state`, `delivery`, `click_executed`, `binding_validation`, `binding_counts`, `request_fingerprint`, clocks and sequence numbers), `resolved_as`, `screen`, `note`, `index`, input_text's input record (`instance_id`, `submitted_text`, `value`, `resolved_by`, `auto_confirm_skipped`), the raw frame a navigation receipt carries (`pending_request`, `game_state`, `screen_content`), pending caption rows and raw pending `index`, an applied action's `retry_safe` and other verdict fields, the raw nested `wait`, `discovery_only` input rows, raw control `index`/`display_index` |
| wait, state | the observation: `story`, `screen_text` (the open panel's or menu page's text rows), `pending`, `buttons`, `controls`, `input_controls`, `status` (only the status line text shows: the game's summary such as day, place and HP; left out when text shows none, and a closed game reads as `stream_closed`/`process`), `game_status` (the game's lifecycle value, when state text prints one), `stat_changes` (a wait's stat and inventory changes; a post-load inventory snapshot reads as `inventory`, the inventory now), `playback_status`, `binding_guidance` and other guidance; state also `operator_policy` (stats and inventory are info's); wait also `wait: {ended_by, timed_out}`, derived as for act's `wait` meta, and `action_outcome` only when it reports an action's transaction (`wait(action_nonce=...)` or an active act it selected); `wait(action_nonce=...)` leaves out the observed action's evidence as act does | `discovery_only` input rows, raw control indices, nonces of resolved actions, `null` fields; a wait's stat changes sit in `status` (friendly `stat_changes`), and the status line is not in it |
| back, back_all, rewind, replay, advance, load | as act, without the `wait` meta unless the tool returned a nested wait | as act |
| save | `ok`/`success`, `slot`, `overwritten`, `previous_name`; a quick save's `next_quick_slot`, `dropped_slot`, `dropped_name`; on refusal `error`, `reason`, `existing_name`, `recovery_files`, `unresolved_locations` | `type`, `nonce`, `confirmed` |
| saves | `saves` rows, `next_offset` | `text` (the same rows, worded) |
| info | `blocks`: each `name` (its path as the headers read, e.g. `STATS/Skills`) with `text` (STATUS), `rows` (stats: `label`, `value`, `note`; inventory: `label`, `quantity`, `type`, `description`) and `children`, or `folded: true` and `summary` for a block the adapter starts closed; `info(node=...)` returns that block as `node`, `rows`, `children`; on refusal (`unknown_info_block`, `ambiguous_info_block`, `info_unavailable`, `unread_story`, `invalid_arguments`) `action_outcome`, `error`, `reason` | `action_outcome` |
| sections | `note`, `buttons` and `controls` of the rows asked for (`binding_guidance` instead of `controls` when no table grants their numbers); on refusal `action_outcome`, `error`, `reason` | `action_outcome` |
| stop, launch | `ok`/`success`, `slot_id`, `session_file`, `game_launch_id`, `profile`, `warnings`, `cleanup_unconfirmed`, `retry_safe`, `error`/`reason` | `null` fields |

A screen observation can include `binding_guidance` when a displayed menu
could not be bound to the current request. Read the screen again before
using a number from that menu. This applies to act, wait and state replies.

Values a later call needs stay in `json`: save slots, recovery paths, profile
`applied`/`skipped` lists, game lists, capabilities, session files.
The text of a tool that is not a story tool (save, launch, games, profiles,
diagnostics, ...) comes from one renderer shared with the CLI
(`vnflight.tool_text.render_tool_text`).

Failed transcript reads report `transcript_unavailable` and
preserve the paging cursor; they are not empty history or cursor expiration.

Public `back` refuses at ordinary dialogue or pauses. Generic Return is confined
to a proven game-menu context, excluding the title screen itself and nested
called screens. A legacy `overlays_only=false` cannot enable story advancement.

Structured `state`, `wait` and `act` responses include a `controls` array for the
numbered controls actually returned in that response. Each row has `number`, `label`
and `source` (`choice` or `button`), plus an interaction `id` when available. Raw shim
indices are diagnostic metadata, not alternative numbers accepted by `act`. Compact,
unnumbered controls are available by label. Enabled empty choice labels are rendered
as `[unlabelled choice]`; disabled rows and captions do not consume a number.

An `act`, `wait` or `state` response may fold a screen section (an adapter's `--- HEADER ---` group)
that the reader or the adapter closed: text shows `--- NAME (closed) ---` and an
item count with the selected rows. JSON drops its rows from `buttons` and
`controls` and lists it in `closed_sections` (`section`, `items`, `selected`).
The `sections` tool's description says once how to see and change folded
sections; replies carry no per-section hint. A section is folded only when it is
unchanged since this reader last received it, in full, folded or listed by
`sections`; numbers and selection are not part of that comparison. A changed one is shown under `(closed; changed)` and listed in JSON as
`{section, changed: true}`. Numbering is the same as with every section open. A
number in a folded section is refused with `section_closed` until a response
shows it; an exact label or id still resolves live, and a partial label into a
folded section is refused the same way. `act`, `wait` and `state` replies fold
alike, as does every other reply that ends with the screen; pending choice blocks
never fold. A reply whose sections all folded still replaces the numbered table. `act`
targets are numbers, labels and ids only; a section's name is not one.

`sections(show=..., open=..., close=...)` (CLI `sections show|open|close
NAME...`) takes section names, each a header as displayed or its name without
a trailing parenthetical hint, resolved against the current screen. `show`
returns those sections' rows with their numbers and clicks nothing; `open` also
makes later replies show them in full, `close` makes them fold. The rows
count as delivered and their numbers work on the next numeric act: on the screen
the last reply showed they join that reply's table; on a screen that moved on
they replace it, and every other section of that screen counts as folded
(`section_closed` for its numbers and abbreviations). A row carried from the
earlier table whose action changed since (target, binding revision or
occurrence), numbered, compact or a choice, is refused by number and
abbreviation with `section_changed`; only rows the reply shows take the
screen's current actions. A numbered table's evidence (interactions and
delivered targets) is an allow-list of the rows the reply printed, as its
renderer recorded them (by interaction id, or by label within the printing
section; folded and format-omitted blocks print none, and promoted or
suppressed actions the reply did not list are never printed), so numbers, abbreviations and the unread-story fence of
an exact label never treat an unshown row as seen. When a moved-on screen holds a
choice menu the reply did not show, no table stands, `controls` is left out and
`binding_guidance` says to read state first. The private state read behind the
reply marks nothing else delivered; timeline boundaries it observes still
apply. The reply is a read: `note` (what `open`/`close` set),
`buttons` and `controls` for the rows, and no `action_outcome` unless refused.
Refusals change nothing: `unknown_section` (lists the screen's sections),
`ambiguous_section` (a short name shared by two sections, which lists the
full names, or two sections with the same header), `section_always_shown` (`close` on a section the adapter declared
`collapse="never"`), `unread_story` (call `wait` first), `state_unavailable`,
`no_sections`, `invalid_arguments` (including an unknown argument). See
[Folded sections](REFERENCE.md#folded-sections-in-replies).

Only a returned decision updates the client's presented binding: the request id,
choices and actionable snapshot the CLI session file saves move with the reply's
numbered table. Reads a tool makes on its own (pre-reads, result waits, recovery
reads) never move it, whatever menu they observe. A CLI response that
withholds a menu while earlier story is queued revokes that binding, including in
JSON mode. The next numeric act must follow a new visible decision. Equal labels are
disambiguated by their captured choice ordinals; label ambiguity still refuses.
Overlay buttons preserve their available `id` and `annotation` fields.

Inventory and stats distinguish an absent sample from an observed empty value.
State snapshots and structured responses may contain `inventory: null` or
`stats: null` when no current sample is available, including after an adapter
capture error. A successful empty sample is `inventory: []` and `stats: {}`.
Consumers must not interpret `null` as the player losing every item or stat.

Text targets retain exact-label, prefix and ambiguity handling in the client. Once
matched, a row with an interaction id is submitted by that id; the shim does not
reinterpret its label. Legacy rows without an id retain the label fallback.
Required choice-setup steps fail closed: a missing button, failed action or unknown
step refuses the act and leaves the menu available. Earlier setup side effects are
not rolled back; the failure is not a claim that the game's state stayed untouched.

A submission with an unknown transport outcome remains pending through transaction
lookup misses. Recovery resends the original payload with the same nonce, including
across CLI invocations. A lookup miss alone never proves that submission was rejected.

`choices --json` returns the decision subset of the state representation (`pending`,
`buttons`, `controls` and applicable guidance), not the old raw `pending_action` or
`interactions` envelope. Redirected CLI output is UTF-8 on every platform. MCP launch
accepts `save_slot` for save/persistent isolation and defaults to a 90-second connection
timeout. Runtime save-isolation startup failures use the launch registration receipt
and exit before connecting, rather than continuing with player saves.

### Delivery recovery

Request publication, dialogue/narration lines and critical receipts share one ordered outbox. Each occurrence keeps its source id and sequence across attempts. Repeated story text is a distinct occurrence, not a coalesced update. Busy replies and missing replies for source-sequenced occurrences retry automatically with bounded backoff; their age is reported as retrying/degraded. Four explicit server faults suspend critical receipt/request delivery, and an explicit rejection suspends it immediately. Story faults become explicit gap diagnostics after their fault budget, while rejected gap diagnostics are counted and retired. Later story and command execution remain behind the retained occurrence. Closing a local interaction can cancel its obsolete request publication, but cannot cancel a story line or command receipt.

The independent, authenticated `/transport` diagnostic endpoint publishes the suspension and a unique suspension id. `recover_transport(retry=true)` (CLI `recover --retry`) requests another four-attempt budget for that exact suspension. Repeating that recovery request is idempotent; an old id cannot unlock a newer suspension. Recovery resends the receipt or request, never the game action. If the bridge rejects the content of a command result (HTTP 400), the shim sends a minimal `receipt_rejected` result for the same occurrence. The operation may already have run, so its outcome is unconfirmed. Rejection of the substitute suspends delivery without a retry option. This and other permanent rejections, including authority or binding failures, require repair and a game restart. Diagnostic status reconciliation continues every two seconds while suspended; mutation retries stop until explicitly requested. Once acknowledged, only the healthy-status report is retried if its response is lost.

This outbox is bounded and in memory, not a durable game-side journal. Restarting the game loses its undelivered queue; recovery across a game process crash is not guaranteed. Source-sequenced observations already admitted to the ordered outbox retry uncertain delivery too. The critical queue holds at most 64 request/receipt occurrences; story has a separate 256-occurrence budget. Screenshots remain replaceable. A full queue can reject new publications with a log message; recovery guarantees apply to occurrences already retained in the queue. Native player or script progression during a prolonged outage can exhaust that capacity. The diagnostic control plane intentionally bypasses story ordering but cannot submit or execute game actions. Old bridge versions without these endpoints cannot recover a suspended new shim; update the bridge and installed shim together.

CLI `wait` streams complete shared-handler responses, using the same decision settling and delivery ownership as MCP. It keeps one deadline across chunks, including quiet chunks. Plain waits and command follow-up waits default to 240 seconds. An explicit launch timeout leaves only its remaining budget for the follow-up wait. Text is flushed before the CLI checkpoints its cursor. JSON uses the shared `story`, `pending`, and screen fields; `poll` remains the raw event interface. Coverage includes shared-handler, real-bridge, and separate-process continuation tests.

## Reading a passage

A public `act`, `adjust`, `input_text` or `wait` that reads story has one
clock across the action receipt and subsequent reads. Each new story line
restarts a 20-second idle timer, even if its wording repeats. Refreshing a
status display or a control alone leaves the timer unchanged. The call stops
reading within a 240-second total budget. The last three seconds are reserved
for composing the reply and binding controls. Earlier caller deadlines and shorter
configured windows take precedence. A decision, prompt, blocking overlay,
held line, ending, title or error ends the read without waiting for silence.
An adapter may declare that a screen still awaits its question. The native
NVL menu preview similarly waits up to five seconds for its request.

When a passage remains open, continue with the indicated `wait`. A named
action nonce keeps the read on that action. The streaming CLI can make
successive reads until a decision or its deadline (240 seconds for a plain CLI
`wait`, adjustable with `--timeout`). A single `advance` dismisses one line.
If it was held, the reply includes the following story through the next stop.
A rewind reads only through its held landing.

## Execution and continuation identity

A client keeps the credentials of its selected binding. A 403 does not trigger retries with other tokens from shared local state, because a reused slot number may belong to another game. Establish a new binding explicitly after a launch or bridge restart.

Credential model 1 is mandatory and advertised by public `GET /status`, together with `bridge_launch_id`. Connections and redirects to non-loopback addresses are refused, and loopback requests bypass proxies. Public health contains no slot inventory.

Loopback HTTP does not authenticate the listening server. A bridge launch ID is
an instance identifier, not cryptographic proof: another process could report it.
If a bridge dies and another local process binds its port, a still-running shim
may send its slot credential to that listener. The current protocol does not
protect against that port takeover. Environments needing isolation from hostile
local processes must also restrict their access to the bridge's network endpoint;
private credential files or separate accounts alone do not close this path.

The bridge admits at most 64 simultaneous connection handlers. Before reading a
body, it limits each authenticated reservation and role to eight handlers; the
agent and shim have separate shares. Slotless public, admin and launcher traffic
each share one role budget. Over-budget requests receive a retryable 503 with
`credential_overloaded`. Aliases and query strings cannot create another share.

When the entire pool is full, the accept loop attempts a non-blocking 503 with
`bridge_overloaded`, without starting another worker. Its small, bounded socket
drain prevents unread request bytes from erasing that response with a TCP reset.
Request-line and header reads share a five-second absolute deadline; trickled
bytes do not extend it. Body and response paths retain their separate budgets.
An overload or connection closure does not resolve earlier attempts at the same
operation; mutating retries must preserve their original nonce and payload.

| Role/header | Authority |
|---|---|
| `X-VNFLIGHT-Admin-Token` | Inventory, bridge reset, launcher provisioning/revocation |
| `X-VNFLIGHT-Launcher-Token` | Create, inspect and cancel its own pending reservations |
| `X-Slot-Token` | Agent reads and command/input submission for exactly one reservation |
| `X-VNFlight-Shim-Token` | Native registration, event/request publication, transport reports and command/input polling for that reservation |

Admin overrides do not grant shim publication or polling authority. Admin use on an agent slot route requires explicit `X-VNFLIGHT-Admin-Override: 1` and a successful audit write. Supplying several credential headers refuses. Nonces are public correlation identifiers, not authority.

Provisioning is `POST /launchers` as admin, then `POST /reservations` as launcher with `game_id`, `game_launch_id`, `slot_token`, and `shim_token_hash` (SHA-256 of a separate random shim secret). Persist the reservation identity, agent secret and shim digest before submitting; retries use exactly that payload. The bridge refuses identical or already-bound credentials.

The launch passes the configured id as ASCII JSON in `VNFLIGHT_GAME_ID` (including on Python 2) and the shim secret as `VNFLIGHT_SHIM_TOKEN`, never the agent's slot secret. For store handoffs those fields instead live in the private launch file; the store opener receives no VNFLIGHT environment. The shim registers through `POST /slots/assign` with its shim header, configured game id, process id, launch id and fresh `shim_instance`. Reloads require the same shim credential and process binding. The bridge registers the reported process ID only when the operating system names that process as the owner of the registering TCP connection (Windows TCP tables; Linux `/proc/net/tcp*` and the process's descriptors). A different owner, or one that cannot be determined, refuses with 403 `registration_process_unverified` and a plain-language `remediation`. The launcher's `GET /reservations/{game_launch_id}` reply carries `game_pid`, `game_process` (the process identity captured at that registration), `registered_at` and `process_verified`; the launcher adopts that process only when `process_verified` is true, never by the executable's folder. Incarnation ids and source sequence numbers are public correlation metadata, not credentials.

The shim secret is not persisted in an agent session or delegated envelope. A launcher's durable session contains its hash only. If the launcher exits before spawning, its saved intent can be inspected and cancelled, but a new launch is required to obtain another secret. `SessionRuntime.shim_environment()` is the launcher integration API. Both credentials can read the reservation's bounded registration-failure diagnostic. Client resets keep their scoped client-reset body and agent credential; a reset carrying shim source evidence requires the shim credential.

Update core, shim and integrations together.

Pending reservations expire after 15 minutes. Ended credentials receive 410 and never regain control or register a replacement, including when an old slot number is requested. A free is not an execution fence for a command already fetched by the game. Live re-provisioning after a bridge restart is unsupported; explicitly clean up the owned game and relaunch.

Mutating slot requests take a per-reservation lock and re-check authorization after acquiring it. Free and native re-registration use that same lock. The bridge-wide metadata lock protects identity and state transitions only; archive and journal disk work does not hold it. A request queued behind free is refused after free completes. A stale registration may read only its own bounded rejection diagnostic, keyed by the exact submitted slot secret and game launch identity; that grants no game or inventory access.

Transaction reads and acknowledgements include both `bridge_launch_id` and `game_launch_id`, plus the slot number and action nonce. Ended reservations retain read/ack authority for their last results; that cannot revive control. After restart, retained history requires its original binding. Evicted results report unavailable and never authorize executing an action again. Lifetime reservation metadata and the retained result-body limit are independent.

Within the same bridge lifetime, an ended reservation also permits `GET state`,
`status`, `screen`, `pending`, `game_state`, and `transcript` using its original
slot credential. This lets a late reader receive final story after the game quits,
including games with no act transactions. Final story is retained losslessly in compressed memory, while live screenshots and screen caches are released. These snapshots share the 128-entry
archive limit. Archived state reports `reservation_ended: true`, with no current
screen, pending request, or executable commands. Mutation routes and the shim's
consuming `GET action` / `GET command` remain refused. Pruned final story returns
410 `result_unavailable`; it is not an empty successful read. Final-story reads
do not survive a bridge restart (historical transaction recovery is unchanged).

Remote `set` (including profile changes) accepts only the shim's explicit
playback and observation tunables. Merely adding a field to `vnf_player` does
not expose it remotely. Credentials, save namespaces, callback hooks and log
directory paths are excluded. Configure `debug_logs` through the launch
configuration; the remote `debug` boolean can still enable logging there.

Session files are versioned credential documents, updated under a bounded exclusive file lock and atomic replacement. They hold bridge identity, launcher credential when provisioned, reservations with their slot secrets, and only locally owned process identities (PID, creation time, executable). Operator files are keyed by URL and bridge identity; agent files are supplied explicitly. Invalid storage is refused rather than replaced with empty state. `.vnflight_state.json` holds reading continuation only; its CLI continuation locks are not used by MCP.

Typed credential files contain `role`, `token`, `bridge_url`, and `bridge_launch_id`; a slot credential also contains `game_launch_id` and `slot_id`. `--session-file` / `VNFLIGHT_SESSION_ENVELOPE` is a path, not inline JSON. `VNFLIGHT_ADMIN_TOKEN`, `VNFLIGHT_LAUNCHER_TOKEN` and `VNFLIGHT_SLOT_CAPABILITY` carry secrets interpreted only with that binding; an environment slot secret must match its stored reservation. Explicit files take precedence over environment, then stored credentials, while malformed supplied inputs refuse. Agents never load operator admin files. All recipients of one reservation secret belong to the same trust domain. When an operator abandons an unverified cleanup it also writes an offline handoff (`cleanup-handoffs/` under the data directory, keyed by bridge launch id and reservation) holding the abandonment audit and an HMAC-SHA256 whose key is derived from that reservation's slot secret; the file holds no secret. A delegated session whose bridge has shut down verifies it offline, records the audit and deletes the file; a file that cannot be read, fails verification, or names another reservation or bridge is ignored with a warning, and stop continues with cleanup unconfirmed. Unimported handoffs are pruned after 30 days, the abandonment audit's retention. Slot-secret holders can therefore verify (and make) these statements, within the same trust domain.


`POST /act` accepts only leased text input (`type: "input"`). Choice and button submissions use the nonce-bound `POST /command` act transaction. Other legacy action types receive HTTP 400 with `reason: "unsupported_legacy_action"` and leave the pending request untouched. `GET /action` returns input leases repeatedly until a native input outcome retires them; it neither delivers choices nor resolves a request on fetch. Authentication and closed/loading-slot checks still apply.

Commands remain queued until a nonce-matched receipt arrives or their transaction is retired. Queue delivery is authorized by the transaction record: only an accepted act in the current generation and decision may be served. Failed, applied, settled, missing and obsolete records cannot execute or block later commands. A dispatched act retired by a load, rollback, free or reset has an unconfirmed outcome unless execution evidence was received; retirement does not prove that the game never ran it. The shim replays cached results for duplicate nonces without executing them again. CLI reading-state reset preserves credentials and process ownership records.

An explicit `command_nonce` first observes the original generic command through the agent-only `POST /command-result` route. Its bounded JSON body contains `name`, `nonce`, optional `args`, and any retained original replay pins (`instance_id`, `reset_generation`, `command_replay_epoch`). The read itself never creates a queue entry or changes a pending command's original lease. Supplied arguments must match the retained accepted payload; nonce-only observation reads the matching command's receipt. This read remains available during admission fences and reservation closure, including retained results after the reservation ends. Shim and foreign-reservation credentials cannot use it. It uses the same retained-result accessor as other generic recovery and adds no generic journal durability guarantee.

Timeline retirement and reservation closure also retire unfinished generic commands, including deferred acknowledgements already removed from the queue. Their terminal receipt has `command_retired: true`, `pending: false`, and `execution_pending: false`. A command never dispatched has known non-execution and `retry_safe: true`; a dispatched or deferred command has `outcome_unconfirmed: true` and `retry_safe: false`. Neither identity can be queued again. Inspect the current state before deciding on another operation; an ended reservation never remains in a nonce-wait loop or extends that wait from an old `expected_duration` hint. Completed native receipts and the originating start/load restoration remain authoritative. A later definitive native receipt for a retained, dispatched nonce can resolve synthetic interruption uncertainty; a delayed pending acknowledgement cannot reverse a terminal result. These generic receipts retain the existing bounded, bridge-lifetime recovery scope.

Before the first generic-command POST, the client retains its exact envelope and replay pins; CLI writes this continuation before sending. The cache is bounded to 64 uncertain commands and excludes text-input payloads. The wire field `command_replay_epoch` records the bridge's running count of accepted command identities. Absence proves non-acceptance only while every identity accepted after that original position is still retained; evicting an earlier identity does not invalidate the proof. An unknown nonce with a valid original position, instance and generation receives `command_not_received`, `accepted: false`, `mutation_may_have_applied: false`, and `retry_safe: true`. The client may then resend only the original envelope under the same nonce. Admission checks the pins atomically; known commands deduplicate before those checks. A game start does not expire the window for playback settings (`set`, `auto_advance_on`/`off`, `fast_forward_on`/`off`): a launch sends its profile while the game is still starting. It does once another setting was accepted after that position, so an old retry cannot undo a newer choice. Every other timeline change expires it. An expired window returns `command_replay_window_expired` with `outcome_unconfirmed`, never permission to execute again. A nonce-only resume without its saved envelope remains observation-only; current pins cannot replace the original ones. A saved load continuation follows the same admission guard when redelivering. Never replace an uncertain command with a fresh nonce. Act transactions keep their separate recovery protocol below. Internal post-input hooks may assign the identity of a first submission; this is distinct from a caller's explicit recovery request.

A changed payload detected against the local original envelope returns `command_retry_payload_mismatch` with `submission_attempted: false`, including when bridge identity evidence has expired. This describes the refused retry; the original command remains unconfirmed. JSON argument types are part of payload identity, so `true` and `1` are distinct.

A successful state response missing valid replay identity is a `command_replay_protocol_mismatch`: restart the bridge with the same build before submitting. A failed state read instead reports `command_identity_unavailable` and can be retried. Neither case submits an unpinned first command.

Load acceptance retains its original event sequence boundary, also returned with its acceptance/recovery metadata. A new observer uses that boundary to distinguish older retained lifecycle events from later supersession; its current transcript cursor and preflight state read are not admission boundaries. When an acceptance reply is lost, the boundary remains unknown until retained admission evidence is recovered. Missing boundary evidence cannot prove supersession from unrelated retained history. Supplied command nonces must be nonempty strings: empty, null, numeric, boolean, or structured values are refused before admission. Public `command_nonce` omission requests a new command; an explicitly invalid value never means omission.

A named profile applies exactly its validated setting keys in one bulk `set` command, whose receipt includes their native side effects. Setting `auto_advance_delay` alone does not enable auto-forward; include `auto_advance: true` to request it. Recovering a profile's command nonce follows the same original-envelope recovery rules and retains its outcome. It never submits a second activation command.

MCP `isError` reports tool failures, including unavailable bridge/read operations, missing or expired reservation claims, and internal exceptions. A game refusal such as a disabled choice, a called screen refusing Back, an unverified click, or a binding refusal remains a normal MCP result (`isError: false`); the body retains `action_outcome` and its refusal details. Pending and unconfirmed game outcomes also retain their body verdict. A failed observation can be both an MCP error and an unconfirmed action outcome. CLI verdict/exit rules are independent: `poll` still exits nonzero on a failed state read, and a transient read refusal can be retried.

Once an action has explicit accepted/applied evidence, a failed follow-up screen read stays in its `wait` result without turning the acknowledged action into an MCP tool error. Direct tool errors and observations without that evidence still set `isError`.

The protocol keeps scheduling receipts (`execution_pending: true`) separate from native execution results (`execution_pending: false`), both with the originating nonce. Every transactional act carries a decision binding from `/state`: game instance, reset generation, timeline epoch, logical request id, shim timeline serial and an actionable-surface digest. The handler captures it when resolving the target, before presentation hooks. Numbered acts additionally require the binding of the controls actually returned to the caller. Text is matched once, with ambiguity feedback; the selected row's internal `args.id` and fingerprint (including annotation) are passed unchanged. An explicit unknown id is never reinterpreted as a label. Display fields keep the label, not the internal id.

The client and bridge share stage-specific decision validation. Before dispatch, a numbered act requires the original timeline, request and complete actionable surface; a label/id act requires the original timeline and unchanged selected row, plus the logical request for story choices. An unrelated HUD/control change does not invalidate a label act. After dispatch, only timeline identity can retire the execution lease: changes caused by the act itself must not erase its eventual receipt. A final nonce-matched receipt can resolve an unconfirmed retired outcome without requeueing it or reviving an old timeline. The shim checks timeline and selected row, including after deferred activation, and the logical request for story choices. The shim stamps `logical_request_id` on requests; explicit resyncs retain it, while a new or resumed-parent request gets a new identity. Screen buttons do not inherit the suspended story menu's request identity. Low-level transactional submissions without an explicit binding are bound by the bridge at admission. Legacy non-transactional acts are refused: act requires a nonce and reset generation. Update the bridge and shim together; the protocol bump prevents an older shim from silently ignoring the guard.

The bridge enforces instance, reset generation and timeline epoch. The shim's own serial advances on start, load and rollback; end and main-menu return are guarded by the bridge epoch at dispatch, not by a separate shim serial increment. This is the limit of the native-side timeline check.

Screen-control occurrence identities last only while each control remains present with the same fingerprint. Leaving and revisiting an identical hub creates new occurrences, so an uncertain act cannot execute on the later visit. Unrelated controls may change without invalidating a continuously present label target. Narration and elapsed time never retire a shim-owned request; explicit resolution or a timeline boundary does.

A story choice that reappears within the same live request retains that request's ownership. An unsubmitted numbered selection may still be admitted when its complete presentation and timeline are unchanged. This does not revive a queued act already cancelled when its target disappeared; that nonce remains cancelled.

Native menu and input wrappers own their request until resolution or withdrawal. A menu left by Jump or another control exception emits `choice_withdrawn`; input exits report `input_resolved` with the cancellation outcome. Endings identify the logical request, so an ending still clears its own resync reissue without clearing a different successor. Narration does not implicitly clear a live request. Screen-input fields have an asynchronous lifetime and retain their explicit field-removal ending.

A local encoding refusal creates no request identity or polling owner. It emits
one gap diagnostic for that native interaction, withdraws any request it was
replacing, and lets the native menu or input continue. Resync reports the refusal;
it cannot reactivate the retired request. A shown input field retries publication
only after its field, screen occurrence or timeline changes. Transport congestion
is different: a serialized request retains its identity and outbox retry policy.

A rendered presentation carries its snapshot and decision together. Poll and lightweight game-state observations include the decision from the same locked read, allowing a response to keep its numbered controls when a later composition read fails or runs out of time. Late screenshot or receipt events cannot lower the observed shim timeline serial. A late final act receipt can confirm an uncertain outcome even after its failure was drained and compacted.

A cached same-nonce submission goes directly to bridge deduplication with its original payload: an already accepted act returns its recorded outcome even if it has changed the screen. A previously unseen nonce must still pass current decision and expiry checks. An uncertain POST may be resent only with its original payload, against the same decision, for at most ten minutes from creation. Its pre-dispatch expiry travels with CLI continuation and is checked by the bridge too. Bridge URLs are loopback-only, so these processes use the same host clock; remote-host wall-clock comparison is not a supported deployment. Expiry cannot retire a dispatched act awaiting its receipt. A changed or expired decision drops the resend payload and automatic selection, retaining the nonce for outcome lookup. A missing transaction does not prove rejection of an earlier POST; the result remains `acceptance_unknown` / `outcome_unconfirmed`. A refused retry is reported alongside that uncertainty, and an accepted retry uses the bridge's transaction reply. A failed state read permits neither resubmission nor a claim that the action was rejected.

A plain `wait()` can keep reading an applied action across several capped replies. Newly delivered dialogue or narration attributed to that action restarts the ten-minute limit for automatic selection. Repeated polls, late deliveries and status updates do not restart it. Reading story never extends the original submission deadline or authorizes another click.

Act failure receipts must name their originating nonce, including failures arriving after output or settlement. A nonce-less legacy failure cannot safely identify the active action and does not change its transaction. Transient transaction-storage errors are retried within the current observation budget so recovered narration precedes the returned menu. An unfinished scheduling receipt or lost bridge connection is reported as an unconfirmed outcome; submission acknowledgement alone must not claim that a choice resolved or trigger recovery advances.

Each slot incarnation has a random `instance_id`. CLI checkpoints include that identity and reset generation, the last visibly rendered decision's epoch, outstanding action nonces, rendered controls, held story and transcript-rescue receipts. Internal probes may adopt a new epoch, but only a visible decision refresh replaces the caller's numeric binding. A failed initial identity read retains the checkpoint's identity for later validation. Held output is released only after validating its known timeline; failed validation leaves it parked. A new instance or reset invalidates both client delivery state and handler presentation caches. A bridge restart also invalidates an abandoned decision: an in-flight act is retained for outcome lookup, never executed again on an identity the new bridge cannot establish. CLI checkpoints retain lookup-only `outcome_unconfirmed` and stronger `timeline_reset` markers, not the accumulating history of normally settled acts. Reusing an address or slot number cannot reuse an old cursor or delivery ledger. `localhost` and `127.0.0.1`, with or without a trailing slash, share the same CLI key. A trimmed transcript reports its retained floor and an explicit gap.

The CLI holds an OS lock for the normalized bridge URL and resolved slot throughout a command, including output and checkpointing. Different slots can progress independently. Calls targeting the same slot (including URL and game aliases) wait up to five seconds for ownership, then report a retryable lock error without consuming the continuation. Slot identity is checked again after acquiring ownership; a replacement slot is refused. Bridge-wide `reset` coordinates with all slot readers through an admission gate. `launch` does not take continuation locks, so another slot can keep reading during registration. `stop` bypasses continuation locks and invalidates the stopped slot's checkpoint generation, so an in-flight reader cannot later overwrite the stopped state. Checkpoint write failures are reported rather than silently ignored. `act`, like `wait`, flushes output before saving delivery state.

Transaction journal appends repair an incomplete final line under the journal write lock before adding more records. This prevents a partial write or flush failure from corrupting the next record; complete records remain intact and buffered events are retried. Existing malformed interior records still fail closed rather than being silently discarded.

Name-only saves retain the original display name in metadata. Only a name that is already lowercase ASCII letters and digits joined by single hyphens (at most 72 characters) maps losslessly to `named-<name>`; any other name (uppercase, spaces, punctuation, non-ASCII or longer) receives a deterministic ASCII alias `namedh-<slug>-<hash>`, the hash taken over the full NFC-normalized name, returned in the save receipt and accepted by load. Python 2 engines refuse explicit non-ASCII save slots before writing because native save enumeration cannot round-trip them reliably; use a display name or an ASCII slot instead. Existing files keep their names. Load by exact physical slot when needed. Overwriting an existing slot still requires explicit authorization.

On disk a name-only save keeps the engine's page-slot shape, page 1 and a single hyphen: its slot is `1-<alias>` with the alias's hyphens written as underscores, because games split the newest slot at the hyphen. In a shared save store (no isolation) the shim writes it as `1-vnf<tag>_<alias>`, with the launcher slot's tag (32 hex digits from `VNFLIGHT_SAVE_OWNER` or the launch file's `save_owner`; a launcher that names no slot gets one default tag), and every save the game writes while vnflight runs it stores the tag as `_vnf_owner` in its JSON metadata (through `config.save_json_callbacks`), in an isolated launch too (with the namespace's tag), though ownership checks apply only to a shared store.

An isolated launch builds the engine's save store from the private save directory recorded at launch whenever Ren'Py builds it (a game's later `config.savedir` change does not move its saves), with a guarded `add`; that directory is known by its exact absolute path (after resolving `.` and `..`), so a spelling that differs only in case counts as another folder; while the run lasts, the engine's `MultiLocation.active_locations` and `newest` select only that directory for every save, load and listing, and every file change of a `FileLocation` in another folder (`save`, `rename`, `copy`, `unlink`, `save_persistent`, `unlink_persistent`) runs on that directory instead (constructing one touches nothing there: the engine's writability test, which creates the folder and writes and deletes `text.txt`, is skipped), so a native Quick Save rotates and writes only there, whatever store instance or location the game installs; vnflight's debug checkpoints are archived and staged under that directory too, and the store is put back to that directory alone at the end of init, periodically, and before each `save`, `load` and `saves`; it publishes one narration row per location left out with `source: "vnflight"`.

A quick save follows the game's rotation and final write (after the game's slot-name callback) per location, comparing destinations by their exact file names: when a name it touches and another of those names, or a name already in that location, are different spellings that differ only in letter case or Unicode form (NFKC/NFKD, lower or upper case; `quick-2` and `QUICK-2`, say), which one filesystem takes for one file and another for two, it refuses with `existing_saves_unverifiable` before anything moves; stock `quick-N` names refuse only beside such a twin; any save refuses the same way, before anything moves, when two of the store's native save folders give file paths that differ only in that way (folders `Store` and `STORE`, say), since the save writer could take one folder's file for the other's. It also refuses with `save_not_own` before anything moves when either would destroy a save that is not `own`. A `save_backend_unverifiable` refusal names the failed check in `backend_check`; `quick_save_disabled_by_game` (the game set the engine's rotation to something other than a function, which disables the standard quick-save rotation; the game may still offer a quick save of its own) and `no_quick_save_rotation` (an engine without the rotation) mean a named save still works.

`saves` marks each row's `owner` as `own`, `slot` (another vnflight slot's) or `player` (untagged). A load of a save that is not `own` refuses with `save_not_own` unless the load carries `other: true`; replacing one refuses with `save_exists` (without `overwrite`) or `save_not_own` (without `other`), and a bare save refuses with `save_not_own` when its quick save rotation would drop such a save. Both checks read the slot's copy in every save location the write or rotation replaces, not only the newest copy the engine loads, and refuse before any file changes; when only an older copy the game does not show is not `own`, the refusal says so and carries `hidden_copy: true`, `saves` marks that `own` row with `other_copies` (`player` or `slot`), and a save with `other: true` lists the older copies it replaced in `replaced_copies` (`slot`, `owner`, `name`). The refusals carry `other_save: true` and `save_owner`.

Load reconciliation retains fresh rows after the authoritative load boundary, including rows delivered in the same batch as confirmation. The shim marks the initial restored snapshot, which is excluded from new story delivery. Neither CLI nor MCP fast-forwards over unclassified fresh narration.

A load's native application and restored presentation are separate confirmations. The nonce-cached command receipt proves application; a retained `load_ready` event carries one complete rendered snapshot, correlated by `restore_id` and the originating nonce. Readiness waits for deferred menu activation so visible choices and their active request identity agree. The bridge applies its screen, game-state and pending controls atomically, retains the original restore boundary, and blocks actions while presentation is incomplete. The client returns load success only after matching application and readiness evidence. A pending timeout preserves the continuation under the same nonce. If submission was uncertain and authoritative state shows no application evidence, a resumed observation may redeliver the exact original request with its original instance, generation and command-replay-epoch pins. The bridge checks those pins atomically at admission and deduplicates known requests; application evidence prevents re-execution. A timeout is not permission to submit a new load nonce. Native UI loads use the same presentation barrier without a command nonce. Fresh narration from an `after_load` label is distinct from replay of the saved statement and remains deliverable.

Ren'Py's `start_callbacks` also run during an automatic return to the title menu. A `game_started` event alone therefore does not clear an ending; subsequent gameplay context, story, or a request confirms a new run. The shim observes context after rendering and retries while idle. It recognizes custom title screens tagged `menu`, corroborated by the engine's main-menu flag, and records story/request evidence even when a brief playthrough fits between context samples.

Gallery replay observations carry `replay: true`, captured before delivery. Their text and controls remain observable, but do not establish a playthrough, change its progress snapshot, or trigger an ending on return to the title. Replay start callbacks do not publish `game_started`; rollback inside a replay still retires its old controls without marking the replay as gameplay.

Layer captions are read from the engine's materialized Text, including registered `ParameterizedText` images with custom names. An unchanged caption on the same tag and layer is one story occurrence; hiding, replacing, or changing it allows a later occurrence. A load includes captions still visible in its restored snapshot without replaying them as fresh narration.

Call-screen controls need not have a script-menu request ID. When an action response displays them, that concrete rendered snapshot replaces the preceding menu's numeric binding. Its target fingerprints and timeline identity remain required on the next numbered action.

Text input delivery remains pending until the shim reports a native outcome. Fetching an accepted input does not remove it: repeated fetches return the same request and input nonce, and the shim claims that occurrence once. A retained critical `input_resolved` receipt distinguishes the value actually returned by the input interaction from cancellation. Clients observe the correlated outcome through the authenticated `/input-result` endpoint; queue acceptance and quiet story polling are not completion evidence. Update the bridge and installed shim together.

Fresh answers to a presented prompt carry `input_prompt_fingerprint` on `POST /act`. This opaque identifier binds the question, mask, request occurrence and timeline without including the default or the answer. The bridge checks it again at admission, including when a prompt was updated under the same request ID. A mismatch returns HTTP 409 with `reason: "input_prompt_changed"`. Read the new prompt before answering. Replays of accepted attempts still observe their original outcome.

Masked input uses a client-generated random `attempt_id` (32 lowercase hex characters), scoped to the request, instance and generation. The client persists this identity, never the text or a password verifier. Replays compare the attempt identity, never the supplied text, and cannot change the original delivery. `/input-result?request_id=…&attempt_id=…` returns `attempt_matches` without exposing the stored attempt ID. A resumed masked attempt observes the original submission; it does not certify that newly supplied retry text matches it.

Client resets carry `request_id` and `issued_against: {instance_id, reset_generation}`. Global admin resets carry a map of slot IDs to these scopes and affect only those slots. A committed replay returns `deduplicated: true`, `outcome: already_applied` and its committed generation. A changed scope cannot borrow an old ID. The CLI reconciles its saved operation after a lost reply and explicitly says when no fresh reset occurred; another invocation then creates a new identity. Scope refusals retire the saved identity only when every unresolved target has changed scope. A global reply retains each slot's outcome, including completed and still-pending targets; pending targets keep the original identity for reconciliation.

Transport reports belong to a shim instance. Reclaiming the same instance preserves its report; replacing it starts with healthy transport. Generation resets preserve the current instance's report, including one received during a delayed commit. A generation publication faults immediately on a proven target mismatch, or after three consecutive internal publication exceptions. Ordinary storage and lock failures remain retryable and reset that streak. Faults report `generation_transition_failed` with restart guidance, including the request that discovers the fault. A fault never proves that a possibly-durable reset did not apply; known identities remain observable and new mutations are refused.

For native `ShowMenu` actions, the shim can confirm entry after the target screen renders in the new menu context. This `navigation_entered` receipt releases admission while the menu remains open; it does not claim that the native call has returned. A subsequent native failure stays associated with that original transaction and cannot invalidate a successor action.

For `back` and `back_all`, a queued native Return is not a completion receipt. The protocol requires a correlated final result after native execution and restored presentation capture; the bridge applies a current scoped snapshot atomically before exposing success. If a later back has already been dispatched, the earlier command's outcome remains recoverable, but its obsolete snapshot is omitted with `presentation_ready: false` and `presentation_superseded: true`. Read state for current controls in that case. This projection also applies when reading a previously current receipt after a later dispatch. Same-nonce retries while the native command is in flight must not execute another Return. Covered parent choices remain owned by the bridge but are omitted from the visible control projection while a native game menu is active.

Native or operator loads preserve the bridge event sequence. Observers discard held rows from the abandoned timeline and resume at the published restoration boundary, while retaining outstanding action receipts. A visible load marker precedes the restored scene in text and structured output. Old transcript rows are not delivered again.

The latest timeline boundary remains available after `game_started` clears load readiness. An observer that misses both transitions resumes at that boundary, without replaying the abandoned run.

After 60 seconds without a native act receipt, the transaction reports `recovery_required`, `outcome_unconfirmed`, and `retry_safe: false`. The original nonce remains accepted and can still complete. Admission stays closed because a delayed shim may still execute it. Recover suspended delivery and wait on that nonce; if the game cannot respond, stop the owned game and relaunch. A new act is refused with `action_recovery_required` and the same guidance, rather than waiting indefinitely on an unexplained in-flight action.

Screen input continuity uses the source declaration and input destination, scoped to the screen instance. Moving an unrelated hint does not create another request; repeated instances with the same declaration and destination receive occurrence ordinals. Stock InputValues expose their identity/equality fields. Custom values can expose those same fields (or the usual variable/field/key and object/dict/screen targets); otherwise continuity falls back to the value's type and declaration within the screen instance. An opaque custom value that silently changes its destination at that same declaration cannot be distinguished from a routine rebuild.

A modal input blocker is a retained `input_blocked` event tied to the accepted input nonce. It reports pending delivery without cancelling the input; native completion clears the blocker.


### Terminal reservation retention

Terminal reservation metadata is retained for 24 hours after end/cancel/expiry,
independently of the smaller result-body archive. Retention expiry can make old
reservation status and result reads unavailable. Pending and claimed reservations
are never evicted to make space. The 4,096-record cap therefore bounds retained
metadata rather than total launches over the bridge lifetime.

An 8-Mibit, four-hash, append-only membership filter remembers retired token hashes
and launch identities. It is never cleared while the bridge lives; slot IDs remain
monotonic. A retired token or launch identity cannot be rebound. Membership false
positives may conservatively refuse a fresh launch with `reservation_identity_retired`;
use fresh credentials/identity or restart an idle bridge if it becomes saturated.
No credential is accepted on an uncertain match. Existing historical archive binding
checks still apply and never authorize by slot number alone.

Retired credentials receive `410 reservation_retired`, including status reads
with the original credential/launch binding. Cleanup on the matching bridge
treats this as terminal and retires the local record. It does not grant process
ownership: a reused or unidentifiable PID is never signalled. Wrong credentials
for a live reservation still refuse cleanup. Launcher and slot binding tombstones
are retained in the same bounded membership filter.

When a native menu returns a value shared by multiple labels, `choice_resolved`
includes `ambiguous_labels` rather than attributing the return to the first label.

The protocol requires explicit native request endings, including `choice_withdrawn`.
The shim timeline serial is monotonic within a bridge reset generation; an explicit
bridge reset (including developer reload initialization) starts a new sequence.
Screenshots never establish or advance timeline authority.

The protocol also binds shim writes to the registered incarnation. `/event`,
`/request` and shim `/reset` carry `_shim_instance`, `_source_lane` and
`_source_seq`; `/transport` carries the incarnation without a sequence. Story
and screenshot deliveries have independent sequence spaces. Exact committed
positions are remembered within a 4,096-position window. Unseen late story rows
inside that window are applied, since an HTTP timeout does not cancel its server
handler. Outside retention the bridge returns `409 expired_shim_position`, not
a duplicate-success acknowledgement. Late screenshots do not replace newer ones.
Retired-incarnation writes and duplicate positions are acknowledged as ignored
before any effect, including reset or game-ended cleanup. Positions advance only
after a successful effect, so rejected or failed deliveries can be retried.
Registration retries from the current incarnation preserve these positions;
registration of a new incarnation retires the previous one and clears its timeline
serial floor. Decisions include the shim incarnation as well as the serial.

A public client reset uses `origin: "client"`, a `request_id`, and the observed
`issued_against: {instance_id, reset_generation}` under its existing slot
credential. It resets story state, not transport incarnation or positions.
Admission state is memory-resident for the reservation lifetime, not a persisted
cross-bridge-restart deduplication ledger. Install the matching core and shim together.

A replacement shim claim supplies `replaces`: the predecessor ID or a list of up to
eight locally known predecessor IDs. One must match the active incarnation. This
handles successive reloads with uncertain registration outcomes; a stray claim
cannot retire the live one. Same-incarnation retries remain idempotent even when
their predecessor is already retired. Initial claims need no predecessor. This is
a handover consistency check, not a new credential boundary.

### Command polling budget

Shim registration advertises `command_poll_timeout`, derived from the bridge's per-slot operation-lock wait plus a response margin (currently 1 + 1 seconds). The raw and HTTP fallback command polls use this budget so a contended slot can answer before the shim abandons the leased command. Advertised budgets are clamped to 1.5–30 seconds; invalid values use 2 seconds. The legacy inline poll retains its short main-thread budget. Network loss can still require the existing command re-serve delay. HTTP 403/410 on slot routes is terminal for the shim: stop polling and relaunch through the owner; there is no automatic reservation adoption.

### Observed screen text snapshots

`GET /screen` preserves its legacy `screen` object. Its `texts` field uses the
existing screen-event delta/echo filtering and is not a full current text list.
New producers may additionally provide a sibling `snapshot_texts` list containing
all ordinary post-transform text observed by the latest admitted complete scraper
sample. `BridgeClient.screen()` adds that list under the same name; it does not
replace `texts`, control rows, screen tags or other metadata. Text snapshot
freshness does not certify that the legacy controls/metadata came from that sample.
The supported walker's existing visibility and text-extraction limits still apply.

An explicit empty list means an observed empty ordinary-text list. Absence means
unavailable, disabled gameplay text scraping, or an older producer. Main-menu
text remains available under the existing main-menu exception. The bridge retires
this separate cache with reset/start/resume and commits restored values only with
an admitted rendered Back/Load capture. Reads during pending restoration omit it.
The optional wire field is carried on scraper `game_state` samples and consumed
before normal state/event projection. It does not create story events or change
public state/wait rendering, action numbering or dialogue echo policy. Producers
that omit it keep the endpoint result without it.

Canonical screen-button interactions carry a positive integer `binding_revision`. The shim advances it when the selected native action binding changes or its owning screen/timeline is retired; auxiliary projections never allocate revisions. It participates in the selected expected-interaction fingerprint without changing control IDs. Whole-presentation comparisons exclude `binding_revision` and `binding_support`: an unrelated rebuilt HUD action does not retire a stable numbered target. Numbered acts retain the selected fingerprint from the response actually shown, require unchanged presentation/timeline/request ownership, and validate that selected binding and occurrence through admission and dispatch. Missing historical button binding evidence requires a new state read. Explicit text labels retain fresh-resolution semantics, then pin the resolved binding. Binding changes still publish, and a changed selected binding still refuses. Upgrade the bridge, client and shim together.

Optional `binding_support` describes captured evidence: `snapshot` for supported binding snapshots, or `identity_only` for opaque actions without an internal snapshot. It grants no execution authority and cannot substitute for a revision or locator. Providers cannot supply this metadata. Older producers may omit it. Refused identity-only targets can carry conditional `binding_guidance`; the actual refusal reason remains unchanged.

Known SDK target, callable and value changes produce `binding_changed` and refuse execution under both policies. Default compatibility policy may execute a structurally selected unproven binding, including retained/rebuilt opaque actions, same-statement fresh lambdas, and equal-value rebuilt native immutable Function arguments. Its terminal receipt says `binding_validation: "unverified"`. No arbitrary object dictionaries, closures or callable bodies are compared as semantic proof. Unchanged supported invocation evidence reports `"matched"`; this does not assert that game state or argument internals were frozen. Exact native bound methods compare receiver and function identities; built-in methods, which are new objects on every read, compare receiver and name. This holds for a callable given as the action itself, inside `Function`, or in a partial. A function, method or class passed as an argument refuses when it is known to be a different one, while a new owner of the same method stays unverified. Different known argument values and named function targets still refuse.

Operators can set `strict_action_bindings: true` in a game entry or its configured `default_profile`; a game value overrides the profile. The default is false. CLI and MCP launch paths resolve this setting before reservation and write an explicit boolean through the launch handshake/environment; an inherited parent environment cannot select a child's policy. Playback profile pushes exclude operator settings, and ordinary remote `set`/`set_profile` cannot change them. Strict mode refuses unverified bindings with `binding_unproven`, including retained opaque actions. Public text and JSON expose unverified dispatch. A failure after dispatch still carries its assessment without claiming the effect succeeded.

Install matching core, shim, adapters and integrations together. Mixed vnflight component versions are not a compatibility target; protocol/API mismatches fail clearly. This is separate from support for the documented Ren'Py engine versions.

Game-state observations carry the live `operator_policy`. The current launch policy is exposed in public state and text; its presence grants no authority to change it. Every `_vnf_queue_native_click` producer, including adapters, must supply a native locator. A missing locator fails before queue mutation. `_vnf_queue_command_click` covers an adapter click owned by an existing non-act command. Roadwarden's `after_input_text` command remains execution-pending until its located Confirm click executes or refuses. Only a successful terminal click receipt yields `auto_confirmed`; failure yields `auto_confirm_error`, and a pending result remains unconfirmed. None of these child outcomes undoes the successful text input or authorizes repeating it.

A normally returning screen click can report `click_render_pending`. A subsequent rendered `game_state` carries its `click_completed_nonce`; the bridge accepts completion only for the same active act, incarnation, timeline and reset generation, with a source sequence after the click receipt. This can complete an unchanged screen. A pre-click hover frame cannot supply that proof, including when its HTTP delivery arrives late. The shim retains the completion frame until critical-queue admission succeeds. Story and nested-menu entry outcomes retain their own execution paths.

Staged target hover has an explicit lifetime within its interaction. Successful clicking does not automatically run `unhovered`: doing so can erase the click's own selection. A new staged hover releases the old claim before validating and entering the new target; refusal and disable clean up the still-owned scope, while replaced screens/timelines retire callbacks without running them against a new context. A tooltip may therefore remain while its successful hover claim is still active. This preserves the agent's selection workflow; it does not claim to reproduce every physical mouse movement.

Binding comparison uses frozen, bounded evidence instead of calling game-defined equality. Trusted SDK families compare their target fields explicitly, including the destination omitted by Ren'Py 6 setter equality. Containers, argument fields and callable captures can supply negative evidence: any established difference wins over uncertainty elsewhere. Equal opaque fields do not establish arbitrary action semantics; globals, descriptor-backed state and mutable closure environments can remain unverified. Strict mode therefore still has compatibility limits, including unsupported engine error-screen action classes.

Unverified redraw continuity retains the original locator/binding evidence rather than recapturing it. Position selects an unchanged visible loop occurrence under default policy, but does not prove opaque semantic continuity; strict mode refuses it. Known selected-row reordering still fails the captured binding check. Root, layer, sensitivity, modal, source/route and historical publication guards apply under both policies. Receipts carry process-lifetime `binding_counts`: `matched_executions`, `unverified_executions`, `binding_changed_refusals`, and `binding_unproven_refusals`. Execution counts increment at actual dispatch (not proof of successful effect), refusal counts at the final binding gate, never for scrapes, previews, or result replay. Setup steps count their own dispatches and aggregate the least-proven assessment into the choice receipt.

Numbered acts retain the previously presented binding revision. Label acts retain their existing behavior of selecting from a fresh state read; an explicitly supplied expected interaction still enforces its captured revision. SDK type recognition captures the init-time engine namespace and prevents later aliases from gaining trust; it does not authenticate classes against earlier game initialization overrides.

`game_state.playback_status.video_playing` is `true` while a video plays on the engine's movie channel with no line, menu, input or called screen beside it; otherwise it is left out. State and wait then say that a video is playing.

Observed pacing is separate from requested configuration. `game_state.playback_status` reports `auto_advance_requested`, the resolved dialogue `mode` when requested, `native_afm_enabled` (or null when unavailable), and `pause_reason`. `native_afm_disabled` means active AFM was requested and claimed but its native enable preference is off, outside a rewind hold. It does not identify who changed the preference or guarantee that all other dialogue blockers are absent. State and wait responses expose explicit resume guidance; observation never reasserts AFM. The guidance says to continue with `advance`, or to resume with CLI `cmd auto_advance_on` or, in MCP, `set_profile` with a configured profile that enables auto-advance.

A button row can carry `playback_control: true`: its whole action is the engine's own Skip, or a change of the auto-forward preference. The shim decides this from the action objects, never from a label or class name, and leaves the field out otherwise. Beside a line that automatic playback is reading, such a button does not end a wait.

### Story delivery policies

Story occurrences retry transient failures with bounded backoff without entering
manual suspension. They keep their source position and causal order with lifecycle
receipts. The shim's local story queue is not itself a command barrier; a queued
lifecycle receipt is. Separately, the bridge pauses new commands while the shared
transport-health report is retrying or degraded, including a prolonged story retry.
That pause clears automatically after delivery recovers. Permanent story rejection produces `delivery_gap` at that
position (`reason=delivery_rejected`, `count=1`). The bounded story queue uses a
coalesced `queue_full` gap when exhausted. Gap events are diagnostics, not evidence
that story progressed. Lifecycle receipts retain explicit recovery on exhausted
retries. Screenshots remain a separate latest-frame lane.

Late delivery: a row the shim resends (a state sample, e.g. an inventory/stats delta,
after a bridge server error or a full queue; or unsent story an utter restart hands
from the old runtime to the new one) keeps its original `_source_id`/`_source_seq`.
The bridge decides lateness: a story or inventory/stats row is late only when the
bridge already accepted a later position from the same source; it then carries
`late_delivery` (`restart` when the shim says so, else `connection`), is never
attributed to the current action, and results show it in one block headed
"(arrived late after a connection problem:)" or "(arrived late after the game
restarted:)", rendered like any other row. A resend that arrives in order is an
ordinary row. `transcript` shows a late row once, before the first later row from
its source. The restart handover keeps a gap that was being sent and stops at a
reset, load or lifecycle item it cannot deliver: story beyond it, or over the story
budget, becomes one `delivery_gap` (`reason=runtime_restart`, `count`). A held
sample from before a load, rollback or reset is dropped, never resent.

The story retry/gap producer and its consumer are paired by the protocol: a
mismatched shim/bridge combination fails the handshake instead of silently losing
these diagnostics.


Crashes can leave journals outside the archive index. Startup retention removes an unindexed journal only after 30 days, with an intact vnflight ownership marker and a provably dead writer. Referenced journals, unreadable indexes, live or unknown writers, links and unmarked legacy files are preserved.

Retained archives are parsed on their first authenticated read, with bounded waiting outside the manager lock. Pruning verifies the journal's seal before deleting it; an index entry alone does not prove a successful free. Staged journal, archive-index and ownership-note files carry writer identity. Cleanup preserves stages whose writer cannot be proved dead, including legacy `unknown` identities with a live or reused PID.

An existing archive index must be readable before the bridge accepts new reservations. An index read or repair I/O failure refuses startup; retry startup once storage is available. Only an absent index starts a fresh slot namespace, so a temporary lock cannot cause old slot numbers to be reused.

CLI mutation exit code 3 means the outcome is unconfirmed; code 2 is reserved for invalid CLI usage. The response preserves the nonce and directs the caller to `wait --action-nonce NONCE` for that same action after reconnecting. Once its outcome can no longer be resolved, guidance instead requests a current-state read and explicitly forbids assuming failure. Input and navigation commands also use code 3 for uncertain outcomes. It must not be interpreted as proof that no input ran or as permission to submit a new nonce. Code 0 includes acknowledged pending operations and does not by itself prove completion; inspect `action_outcome`.

The shim's wire encoder stringifies sets, custom objects and non-finite numbers (`nan`, `inf`, `-inf`) before JSON publication. Non-finite dictionary keys use the same text policy; a conversion that would merge keys is refused. Invalid dictionary keys, cycles and malformed Unicode are refused locally. JSON object key order is not significant and can differ on Python 2's fast path. An unencodable result preserves explicit execution evidence; completed success implies `execution_applied: true`, while pending success alone does not. An encoding failure is not permission to run the command again.

Shim credentials separate bridge API roles, not processes running as the same OS user. A process with same-user shell or debugger access may read the game's environment or store handoff file. Do not treat this API boundary as a sandbox against a shell-enabled agent. The shim can publish and poll `pending`, `action` and `command`; it cannot consume agent transaction/input receipts or issue a client-origin reset. Registration diagnostics are bounded by reservation retention and are unavailable after that identity is evicted.

## Process identity and session maintenance

On Linux, owned-process cleanup records the kernel start ticks and boot identity;
wall-clock changes do not affect ownership.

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

## Remote setting validation

Remote settings use declared types and ranges. Both polling intervals must be finite
and between 0.01 and 60 seconds; invalid values are refused before mutation.
`enabled` is local-only: remotely disabling polling would prevent its acknowledgement
and any later command from arriving. Use `stop` to end an owned session instead.
