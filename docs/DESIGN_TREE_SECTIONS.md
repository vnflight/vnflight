# Tree sections: collapsible screen sections in replies

Status: implemented.

## Problem

Every `act`, `wait` and `state` reply ends with the current screen. Adapters group buttons into
named sections (`--- MORNING CATEGORIES ---`, `--- MAP ---`), and many of
those sections are long static lists. A reply that repeats four unchanged
lists of 13 names after each click costs more tokens than the story it
carries.

## What the reader sees

Replies show the screen as its existing named sections. Each section is
open or closed.

- Default: every section is open, so a game without an adapter, or an
  adapter that declares nothing, reads exactly as before.
- A closed section renders as its header and one line of game information:

  ```
  --- MORNING CATEGORIES (closed) ---
  13 items, selected: Weapons
  ```

  The info line holds only the item count and the rows the game marks
  selected. The header shows the section's short name (the header without a
  trailing parenthetical hint) when no other section on the screen shares it.
- Replies carry no tool hints. The `sections` tool's description (MCP schema
  text and `sections --help`) says once how to see a folded section and
  change which sections replies fold. That costs one tool definition
  read every turn instead of a line per closed section.
- JSON replies drop a closed section's rows from `buttons` and `controls`
  and list it under `closed_sections` as `{"section", "items", "selected"}`.
  A closed section shown
  because it changed is listed as `{"section", "changed": true}` and keeps
  its rows in `buttons`. The key is left out when nothing is closed.

`act`, `wait` and `state` replies fold alike, and so does every other reply
that ends with the screen (`load`, `back`, `back_all`, `input_text`,
`adjust`, `drag`, `advance`, `rewind`, `replay`): one rule, the same reader
choices and adapter defaults, the same rendering, numbering and evidence. A
reply whose sections all folded, or whose format left every row out, still
showed that screen: its numbered table, empty of numbers but holding its
folded sections, replaces the last one, so a number from an earlier reply is
refused with `section_closed`.

A command that acts and then waits (CLI `load --wait`, `cmd ... --wait`,
`back --wait`, `back_all --wait`, `advance --wait`, `rewind --wait`,
`replay --wait`) shows the screen once: the action's reply carries its
outcome, story and notices but no screen (no menu, buttons, inputs or bar
values), and records, binds and delivers nothing (its reads are private);
its receipt line and the images of its story are shown with it. The wait
that follows renders the screen, folds it against what
the reader had read, and binds its table. An action that was refused or
failed shows its own screen, as without `--wait`. A raw command whose
receipt also carries the screen in a nested wait shows it once, folded.
A reply the CLI withholds behind unread story carries no screen at all, not
even its folded sections, and says to read that story first.
Only categorized button sections fold. Story text, change notices and
pending choice menus (the `--- CHOICE REQUIRED ---` block and the actions
listed inside it) are never folded: a choice menu is a decision, not a
section.

## Changed sections stay visible

A closed section is folded only when nothing it would show has changed
since the reader last got it. The comparison is against what was actually
delivered to this reader (any `state`, `wait`, `act` or `sections` reply
that showed the section, open, folded or listed), never against a
pre-click scrape, which can hold a menu the reader never saw.

- The fingerprint covers each row's label, annotation, description,
  disabled marker and order. It leaves out the selection (the info line
  names it) and the global numbers (a row added above a section moves its
  numbers, not its rows; numbers in a closed section are refused anyway).
- If the fingerprint differs from the last delivery, the section is shown in
  full under `--- NAME (closed; changed) ---`, and that delivery becomes the
  new reference. The next unchanged reply folds it again.
- A section the reader has never been shown (an adapter default on first
  sight) renders closed. The folded lines deliver that version, so when the
  rows change later (a class list that follows the chosen category), the
  section is shown in full once.
- A frontend that withholds a reply after it was composed (the CLI's queued
  story guard) restores what was recorded as delivered.

## Surface: the sections tool

`act` only plays the game: its target is a number or a control's label or
id, as before sections existed. A target that happens to equal a section's
name is a label like any other, so `act(target="LIST")` clicks a button
labelled "List" and never reads a section. Reading and folding sections is a
separate tool, so the two intents never share one argument.

MCP `sections(show=..., open=..., close=...)`; CLI `sections show NAME...`,
`sections open NAME...`, `sections close NAME...` (one of the three per CLI
call). Each MCP argument is a section name or a list of names.

- `show`: lists the section's current rows once, with their screen numbers.
  A closed section keeps its `--- NAME (closed) ---` header over the rows;
  an open one shows its normal header. The reader's folding choice does not
  change.
- `open`: later replies show the section in full, and this reply lists
  its rows as `show` does.
- `close`: later replies fold the section. Refused for a section the
  adapter declared `collapse="never"`.

Nothing is clicked in the game. The tool's description reads: "Replies
(act, wait, state, load, ...) may fold a long section into a '--- NAME (closed) ---'
header with an item count. sections(show="NAME") lists its rows and their
numbers without clicking anything; open and close set which sections later
replies fold (open also lists the rows)."

### Names

A section is named by its header as displayed, or by its short name,
case-insensitively. Names resolve against the current screen: the tool reads
state privately (nothing is published by that read) and looks among the
sections that screen shows. There is no pending choice for a screen not yet
shown: with no sections on the screen the call is refused.

Every name is checked before anything changes; a refusal changes nothing.

| Case | `reason` | Text |
| --- | --- | --- |
| Name matches no section | `unknown_section` | `No section named "X" on this screen. Its sections: "GROUPS", "LIST", "OTHER".` |
| Short name shared by two sections | `ambiguous_section` | `"PICKS" names more than one section: "PICKS (morning)", "PICKS (afternoon)". Use the full name.` |
| Two sections with the same header | `ambiguous_section` | `"PICKS" names 2 sections with the same header; they cannot be told apart by name.` |
| `close` on a `never` section | `section_always_shown` | `"MAP" is always shown; it cannot be closed.` |
| The same section opened and closed | `invalid_arguments` | `"LIST" cannot be both opened and closed.` |
| No names (empty values count as absent) | `invalid_arguments` | `Name a section to show, open or close.` |
| A value that is not a name or a list of names (at most 32, each at most 200 characters) | `invalid_arguments` | `show must be a section name or a list of section names, as their headers read.` |
| An argument other than show, open, close or format | `invalid_arguments` | `Unknown argument 'toggle'; sections takes show, open and close.` |
| Unread story comes before the screen | `unread_story` | `Unread story comes before this screen; nothing was shown or changed. Call wait() to read it first.` |
| The screen shows no sections | `no_sections` | `The current screen shows no sections; nothing was shown or changed.` |
| The screen cannot be read | `state_unavailable` | `The screen could not be read; nothing was shown or changed.` |

### Reply

Text: one note line when `open` or `close` applied, then the rows asked for:

```
Replies show "LIST" in full from now on.

--- LIST ---
  1: Alpha
  2: Beta
```

`close` alone replies `Replies fold "LIST" from now on.` JSON has
`note`, `buttons` (the rows asked for, by category) and `controls` (their
numbers). The reply is a read, not an action: no `action_outcome` in text
or JSON, and no `execution_applied`.

### What a sections reply delivers

A sections reply adds only what it shows: its rows, their numbers and the
action each of them has now. Everything else about what the reader has seen
stays as it was before the call. The state read behind it is private: it
records no screen text, section or decision as delivered, and a refusal
changes nothing the reader was shown. Timeline boundaries the read observes
(a load, a rollback, a new game instance) take effect as they would on any
read: they describe the game, not the reader.

A numbered table records the bridge's decision for the screen whole (the
bridge needs it to admit an act), but its evidence, the interactions and
the set of `delivered` targets, holds only what the reader was shown.
Numbers, abbreviated labels and the unread-story fence of an exact label read
only that evidence, so a row the reader was not shown, or was shown with
another action, never counts as seen. This holds for every kind of row act
resolves: numbered and compact buttons, choices, pending actions, keys and
sliders. An exact label or control id still resolves against the live
decision, as it always does, behind the unread-story fence.

Every reply's evidence is an allow-list of the rows it printed, recorded
by the renderer as it emits them, never read back from the text: the button
block records the categories it emitted after its format's filtering (a
quiet wait omits navigation and info) and after folding (a folded section
emits its count, not its rows), and the choice block records the pending
choices and actions it lists. A row is identified by its interaction id, or,
without one, by its label within the section or block that printed it, so a
same-label row elsewhere never counts as printed and labels holding ":", "|"
or "(" need no parsing. A row the screen holds no place for (a promoted or
suppressed action outside the choice block) is never printed. An
abbreviation therefore cannot reach a row the reader never read. Rows a read
found changed stay changed until a reply shows them, and a repeated
identical sections read leaves the table unchanged. A sections reply builds
its evidence like this:

- When the screen is the one the reader's last reply showed, the earlier
  evidence is carried row by row, in screen order, with its original action
  while the row's
  target identity, binding revision and occurrence still match, and the rows
  the reply shows take their current action. A row the game rebound since
  (the same "Use" button now using another item) or one the reader was never
  shown is refused by number and abbreviation; for a section row the
  refusal names it (`section_changed`):
  `Did not act: 1 in "ITEMS" changed since it was shown. Call sections(show="ITEMS") to see it.`
  A row outside every section (a choice) points at a full read:
  `Did not act: 1 changed since your last full reply. Read state() to see it.`
  Sections folded in the earlier reply stay folded unless shown now.
- When the screen moved on since, or no table was shown yet, the evidence is
  the shown rows alone; every other row is refused, with `section_closed`
  for rows of the screen's other sections.
- When the screen moved on and holds a choice menu this reply did not show,
  no table stands: numbers and abbreviations ask for a fresh read. The reply
  then carries no `controls`, and its text ends with
  `These numbers are not confirmed for the current menu. Read state() before choosing by number.`
  The next reply that shows the screen lists those sections in full once,
  so the read it points to grants their numbers; an explicit `open` or
  `close` of such a section replaces that once-only listing.

What act's resolution reads, and what a sections reply does to it:

| Read by act | After a sections reply |
| --- | --- |
| Table `controls` (number, label, id, section; pending rows too) | earlier rows kept while their action is unchanged; shown rows added; others left out |
| Table `interactions` (evidence for numbers, abbreviations, drag endpoints) | earlier delivered rows carried with their original evidence while unchanged; shown rows with current evidence; nothing else |
| Table `delivered` (targets the reader was shown) | the targets of those interactions; the unread-story fence and abbreviations read only these |
| Table `decision` (identity, surface, all target occurrences), `snapshot`, `request_id`, `choices` | the screen the read saw, for admission; never read as "shown" beyond `delivered` |
| Table `closed_sections` (number, id and label of rows not shown) | earlier folded sections minus the ones shown, plus changed and unshown rows; words the refusals |
| Client `last_request_id`, `last_choices`, `last_actionable_snapshot` | move with a published table; cleared with a cleared table; a refusal or a close-only call leaves them (the private read records nothing on the client) |
| `last_rendered_epoch` (the timeline the numbers belong to) | moves with a published table |
| `last_shown_decision` (fence of the last whole reply, narrowed to its delivered targets) | kept |
| Client read caches `observed_actionable_snapshot`, `last_presentation`, `last_decision_state` | kept: the private read records none (no read ever moves the three fields above) |
| Screen-text receipt and delivered-screen hint | kept: the private read records neither |
| Section digests (`seen`) | refreshed for shown sections only |
| Open/closed choices | changed only by `open` and `close` |
| Timeline boundaries (load, rollback, new instance) | applied, as on any read |

## Persistence

The reader's view is kept per game for the session: in memory for an MCP
connection (a `bridge_connect` to another bridge starts fresh), in the
session file for the CLI. It holds the open/closed choices (keyed by the
displayed header) and what was delivered of each section (keyed by
category). A section the reader has not opened or closed uses its adapter
default.

## Numbering

Numbers are allocated as if every section were open, so a number never
changes meaning when a section opens or closes. A gap in the visible
numbers (1-3, then 17-20) is expected.

- A number inside a closed section is refused, pointing to the sections
  tool:
  `Did not act: 7 is in the closed section "MORNING CLASSES". Call sections(show="MORNING CLASSES") to see it.`
  (CLI: ``Call the CLI `sections show "MORNING CLASSES"` command to see it.``)
  A numbered act binds to the table the reader was last shown, and that
  reply did not show the row. After `sections(show=...)` or `sections(open=...)` shows it, the number works.
- An exact label or control id inside a closed section is accepted. This is
  the existing rule for labels: an exact label names its target and resolves
  against the live decision, whatever the last reply showed.
- A partial label that would resolve into a closed section is refused the
  same way as a number: abbreviating a row presumes the reader saw it. When
  the last reply's table could not be bound at all, no closed rows are
  recorded and this check does not run; numbers are refused there anyway.

The automatic retry of a transient refusal compares tables without the
closed rows the reader was not shown.

## Adapter API

`_vnf_register_button_category(name, header, compact=False, collapse="open")`

`collapse` is one of:

- `"open"` (default): shown; the reader may close it.
- `"closed"`: starts closed; the reader may open it. Use for long static
  lists whose selection is the interesting part.
- `"never"`: always shown; `close` is refused. Use for navigation the reader
  must always see (travel, the map).

A built-in category (`navigation`, `other`, `info`, ...) may be registered
again under its own name to set `collapse`; its header stays the built-in
one. The value travels in the existing `button_categories` payload and is
omitted when it is `"open"`.

## Agent cost

| Message | When | Cost |
| --- | --- | --- |
| Closed header and info line | each act, wait or state reply, per closed section | two lines instead of the rows |
| `sections` tool definition | every turn, in the tool list | one short tool |
| `(closed; changed)` header suffix | a closed section changed | two words |
| `sections(show=...)` | the reader asks for a closed section | one call, the section's rows only |
| `open`/`close` note | a folding choice applied | one line |
| Closed-number refusal | a number from a closed section | one refused call; `sections(show=...)` recovers |
| Partial-label refusal | an abbreviation into a closed section | one refused call; the exact label works |
| Name refusals | unknown, ambiguous or always-shown name | one refused call naming the sections |

## Out of scope

- Folding pending choice menus or the actions inside them.
- Per-row collapse, nested sections, and automatic closing by the host. Only
  the adapter default and the reader's choices close a section.
- A dedicated message for a `drag` or `adjust` number inside a folded
  section; those refuse with their usual "not displayed" wording.
- Section-specific code in core or the shim: games opt in through their
  adapter.
- Game information outside the screen (stats, inventory). It is the `info`
  tool's, which has its own blocks and fold defaults
  (`_vnf_register_info_block`), no reader preferences, and records nothing;
  only the name matching rules are shared with `sections`.
