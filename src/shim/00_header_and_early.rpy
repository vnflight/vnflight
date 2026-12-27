## ============================================================================
## vnflight shim — lets an AI agent (or any bridge client) play this game
## ============================================================================
##
## Generated from src/shim/ and src/vnflight/target_matching.py by
## build_vnflight.py -- do not edit vnflight.rpy directly; edit src/shim/ and rebuild.
##
## `vnflight.py install-shim` copies this file into a Ren'Py game's `game/`
## folder. It stays inert until the game is started by `vnflight.py launch`
## (or was installed with --always-on), then talks to the vnflight bridge.
##
## The shim:
##   1. Captures all narrative text (dialogue, narration, scene/show/hide).
##   2. Intercepts menu choices and text input.
##   3. Communicates with a Bridge Server over HTTP.
##   4. Supports hybrid mode: both user and external agent can provide input.
##   5. Auto-advances dialogue with configurable delays.
##   6. Optionally captures screenshots for vision-capable models.
##   7. Supports game commands: start, save, load, rollback, quit.
##   8. Detects main menu and game menu contexts.
##   9. Captures and reports inventory and character stats to the bridge.
##   10. Supports registered game commands for inventory changes.
##
## Configuration is done via the `vnf_player` object defined below.
## The bridge server should be started before launching the game.
##
## Inventory/Stats:
##   - The `_vnf_get_inventory_stats()` function captures current inventory and stats.
##   - Games can override this function to customize how they expose data.
##   - Inventory/stats are included in choice_request events and can be pushed
##     as periodic updates via `inventory_update` and `stats_update` events.
##   - Inventory changes use registered commands; POST /inventory is retired.
## ============================================================================

## We use init offset -990 so we hook early but after Ren'Py's own init.

python early:
    pass

# Story observations deliberately follow Ren'Py save/load and rollback. Keeping
# immutable plain tuples here avoids native runtime objects in saves.

