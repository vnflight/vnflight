# Known issues

This page lists known limitations and open issues in the current vnflight release that you or an agent playing through vnflight may run into. Most are rare or cosmetic. If you hit a problem that is not listed here, please report it on the issue tracker with the game, the Ren'Py version and the vnflight output you saw.

## Starting a game

- Games that use Ren'Py before 6.99 or Python before 2.7 are unsupported and may fail to parse the shim. The game may show a script error while vnflight waits for it to register. Check the engine version in the game's `log.txt` and remove the shim from unsupported games.

## Playing and choices

- Numbered `act` calls sent together in one batch use whichever menu the previous call's reply published, even if the agent has not read that reply yet. Opening a panel or taking a sub-action can also renumber the choices. Workaround: when sending several actions at once, act by label instead of by number.
- An information pop-up that appears just before the choices can shift the choice numbers, so a numbered `act` may be refused as if the menu had changed. Workaround: read `state` again and act on the new number, or act by label.
- Right after a menu appears, a choice that the game draws greyed out can briefly be listed as enabled. Acting on it is refused. Workaround: read `state` again.
- A hyperlink that is mostly covered by other on-screen elements may not be listed, even when a small part of it is still clickable. There is no verified workaround; closing the covering panel may expose it.
- Highlighting a control before acting on it is purely visual: it does not run the game's hover code (`hovered` actions, hover sounds, tooltips). The click itself does.
- Label matching can disagree for labels that contain the Turkish dotted capital İ. Workaround: act by number.
- Before a choice, the last line is dropped when it repeats one of the two lines before it, because many games repeat a line as the menu caption. A line a character really says twice right before a choice is therefore shown once (JSON output and the transcript keep both). Workaround: set `VNFLIGHT_DEDUPE_MENU_CAPTION=0`.
- Text that a game draws twice as separate widgets, for example a shadow effect, can appear twice.
- Slider rows show the slider's raw position, not the value the game displays.
- A bar, icon button or drag without its own text is named only from a label in the same box, grid row or grid column. Controls placed freely on the screen or in a scrolling grid (`vpgrid`), and several controls under one heading, stay unnamed; an unnamed bar is left out of the bar values line. Workaround: select icon buttons by number; an adapter can name bars with an input control transform.
- With the `external` profile, a menu whose only options an adapter hides can appear as a choice request with nothing to pick. In games without an adapter, a menu that contains only captions can also appear as a choice request.
- A drag whose drop makes the game jump to another scene is reported as delivered but not confirmed, because vnflight cannot tell whether the intended drop took effect. Workaround: read `state` to see where the game went.
- If several calls run in parallel against the same game, a `rewind` can undo a choice that another call has just made. Workaround: do not run actions on one game in parallel.
- A busy session can show the raw message `Outcome unconfirmed: reservation_busy`. Workaround: follow the recovery guidance in the reply, and when it gives an action nonce, retry with that same nonce; a new nonce counts as a new action.
- A `notify()` pop-up message can appear after the dialogue line that follows it, not before.

## Waiting and pacing

- `act` can return "No choice yet" while the story is still playing, for example during long voiced lines; the menu then arrives a few seconds later. Workaround: call `wait`.
- After `input_text`, a reply that ends on a called screen can take about 12 seconds.
- At an untimed pause with a HUD that has a return button on screen, auto-advance stops. Workaround: call `advance`.
- An ordinary dismissible bare `pause` with no duration ends by itself after `pause_timeout` seconds (5 by default, longer while text is on screen), so the story moves on without waiting for a click. Change the cap with `set pause_timeout <seconds>` or `"pause_timeout"` in a profile; the `external` profile fast-forwards such pauses instead.
- After a game ends, a `wait` that has nothing pending may need one more `wait` before it reports the end.
- When the game's fast skip passes already-seen lines (for example with the default GUI's right-click Skip), those lines are not delivered. You see one note with the number of lines skipped.

## Text input

- A form that rebuilds its repeated input fields on every redraw cannot take typed text. When vnflight sees the field change before typing starts, it cancels the request with an explanation and writes nothing. If the change happens later, the original field may already have received part of the answer, or Enter may already have run. Workaround: read the `input_text` reply before answering again.
- After the game has ended, `input_text` says "No text prompt is active" instead of saying that the game ended. Workaround: read `state` to check whether the game is still running.

## Timed choices

- Real-time minigames (reflexes, aiming, timing a key press) are not supported. A mod for the game, or a person at the keyboard, can get past them.
- Timers started from Python code rather than from a screen `timer` are not detected, so a decision is not held for them and they are not reported.
- During a decision made with `show screen` plus a bare `pause` (rather than a menu, called screen or input), timers on that screen keep running, even with `timed_choices` set to `hold`.
- A cosmetic repeating timer that shares its action object with a button whose `If()` has a Jump branch is held, and that Jump is listed as a possible timeout outcome. Separate action objects behave normally.
- On Ren'Py 6.99, a timer whose screen first appears while a modal screen is already open can be offered as "Let the time run out", but choosing it does nothing until the modal closes. Ren'Py 7 and 8 are not affected.

## Saves and loading

- A bare `load()` with no slot or name loads the newest quick save, never a newer autosave or named save, and refuses when there are no quick saves. Workaround: pass a slot or name (`saves` lists them).
- Without save isolation, vnflight's saves stay in the game's save folder beside the player's and sync through the store's cloud; the game's own Load screen may not list the `1-vnf…` named saves, and vnflight has no tool to delete them. Workaround: launch with save isolation, or delete them from the save folder by hand while the game is running: a store with cloud saves restores a file deleted while the game is closed at its next launch.
- In a shared save folder, the game's own autosaves during a vnflight session push the player's older autosaves out, and clicking the game's own Save, Quick Save or delete buttons through `act` skips the `other=true` check that vnflight's `save` and `load` make. A game started outside a vnflight launch tags none of its saves. Workaround: launch with save isolation where the store allows it, or keep saves you care about in named slots.
- An isolated launch leaves a save location the game adds itself (a store build's cloud folder, for example) out of the run, so that run's saves stay in its private folder and do not sync through the store's cloud. A game that writes into such a folder by its own means, outside Ren'Py's save locations, is not covered. Workaround: none needed for vnflight's own saves; use a shared launch when the run's saves should sync.
- Some games add a save location of their own (a cloud sync, for example) that cannot rename saves. The engine's quick save and autosave rotation then fails in that game for players too, so a bare `save()` reports that the quick save slots could not be prepared. Workaround: save with a slot or name.
- After a stats or inventory update is lost to a connection problem and then replaced by a newer one, its change notice can be missing. The current values shown are correct.
- If more than about 4 MB of transcript is waiting to be read when you load, older unread rows can be skipped without a gap note. A single extremely large row can likewise make a full `state` read return no rows; `transcript` still shows them.

## Endings and restarts

- Ending detection is a heuristic. Leaving gameplay for the title screen counts as the end of a run, so a game that returns to its title mid-story (a chapter select or a title-screen hub) may be reported as ended, and an ending that never leaves gameplay (a credits loop, a final screen waiting for quit) is not detected.
- A game that replaces its title screen with its own `main_menu` label may never report the end of a playthrough; with a `main_menu` label that only returns, the story silently restarts from the beginning.
- When a game restarts itself, only the story after the last decision is carried over, and some status rows can be dropped without a gap note.
- A command sent at the moment the player starts a New Game in the game window may run in the new game.

## Install and launch

- On a private bridge, MCP `launch` first stops the game this session is playing (unsaved progress is lost) and starts the new game with auto-advance on. Workaround: save before relaunching. For line-by-line play, follow the launch note: set `auto_advance` (and, if it is enabled, `auto_advance_on_start`) to false; CLI `launch --no-auto` leaves auto-advance to the game's profile, which can still turn it on.
- `fetch-mods` refuses a whole adapter snapshot if any adapter in it, including one for another game, requires a newer shim API than the installed shim supports.
- An isolated launch refuses a source project that contains symbolic links or junctions. Workaround: give the game an explicit private copy.
- A private project refresh ignores path case on every system, so on a case-sensitive drive a source folder whose name differs from a protected folder (such as `saves` or `cache`) only by case is not copied.
- `inspect` can report the status as unknown, without an error, when another call replaced its state read. Workaround: call it again.
- On very long sessions with large terminal-style panels, each `transcript` page can transfer tens of megabytes, and the final lines of an ended game can be slow enough to read that the read times out.

## Platforms

- On Linux, use native builds. Windows builds under Wine or Proton cannot register because vnflight cannot verify their process identity.
- macOS is not supported yet: vnflight cannot tell whether a game it launched is still running there, and it does not plan launches of `.app` bundles, so recovery after a crash and isolated launches fail. Workaround: use Windows or Linux.
- Windows: isolated launches of Ren'Py 6 and 7 games are refused when the vnflight data folder path contains characters outside the system's ANSI code page (for example some non-Latin user names). Workaround: set `VNFLIGHT_DATA_DIR` to an ASCII path such as `C:\vnflight-data`.
- Windows: isolated launches are refused when the private save folder under the vnflight data folder is too deep for the game's own files there to fit in 259 characters; the refusal names the folder and how much shorter it must be. Workaround: set `VNFLIGHT_DATA_DIR` to a short path such as `C:\vnflight-data`.
- In image handoff folders on drives without hard links (including FAT and exFAT), a log reader on Linux can briefly see an incomplete frame and a crash during a write can leave one behind. On any system, coarse timestamps can let a cleanup remove a frame that another reply reused. Agents still receive their images.

## Images (experimental)

- Images are off by default (`see_visuals`). When on, there is no limit on the number of images, only byte limits, and those are generous: by default up to 1.5 GiB of image history per game on the bridge and 512 MiB in the game's outbox.
- A single line can produce several near-identical frames, so long scenes produce many images. Some MCP clients drop earlier images from the agent's context once their request limit is reached.
- Some frames are captured while text is still typing, some show the choice list cut off at the screen edge, and occasionally a picture arrives one line early. In one case a reply printed the choice list before that step's images.

## Unusual game code

- A game that rebinds its dismiss key at runtime without clearing Ren'Py's keymap cache can lose a screen question that is still the only way forward until the cache is rebuilt.
- A screen dismiss bound directly to a gamepad event name is not recognized as a way out, so the screen is reported as waiting for a control although a pad press dismisses it.
- A game that wraps Ren'Py's event compiler or uses unusual key-name objects can have its own code run while vnflight inspects the screen's dismiss bindings.

## Specific games

### Roadwarden

- One run can report two endings: the one inferred from the return to the title and the one the adapter recognizes.
- Map arrows are compass bearings from the marker the game draws for your position, not road directions, and the markers move when a place becomes explored. Some places (Bog Crossroads, Bog Road, Ruined Shelter, The Pier) show no arrows.
- `act Travel` in a village, or Travel pressed during a conversation at The Pier, can open the read-only map instead of the travel map.
- The read-only map accepts only full place names, not short forms (for example "Ruins" for "Ruined Village").
- After `advance` is refused under a menu, journal lines can appear as disabled controls instead of information.
- A `back_all` that simply closes the inventory can end with advice that the game disables rewind and to use `load`. You can ignore that advice in this case.

### Slay the Princess

- An `act` can end on the last voiced line before a menu, with the menu arriving a few seconds later. Workaround: call `wait`.
- On the first run, choosing English on the language screen replies "Nothing new". Workaround: call `wait` once; it shows the main menu.

### Echoes of Tomorrow

- The status line shows where Marcus is expected to be, which the story can contradict.
- "APPLY ROUTING // 7 MIN" can appear as a disabled row without a reason, while neighbouring unavailable rows give one.
