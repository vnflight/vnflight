## ============================================================================
## Game Start Hook -- notify bridge when the game actually starts
## ============================================================================

init 999 python:
    def _vnf_start_callback():
        global _vnf_label_history, _vnf_current_progress_node, _vnf_visited_progress_nodes
        # _start_replay invokes the same callbacks after cleaning the store.
        # The replay's context is temporary; the live run and its history are not.
        if _vnf_in_replay():
            return
        if vnf_player.enabled:
            _vnf_reset_timeline_state("start")
            _vnf_defer_progress_baseline()
            _vnf_runtime._vnf_restore = None
            _vnf_runtime._vnf_restored_story_origin = None
            _vnf_commit_pending_menu_caption()
            _vnf_reset_nvl_capture_state()
            # Unlike nvl_clear, a game start cannot still owe the callback for
            # a just-drained say. Retire inverse ownership from the prior run.
            _vnf_nvl_prepublished_callbacks[:] = []
            _vnf_reset_overlay_instance_generations()
            # A new run has visited no labels.  Left alone, the previous
            # run's ending label kept its game_terminal progress node
            # "visited", every scrape of the new game reported terminal, and
            # the bridge re-latched its end-of-run freeze: the footer showed
            # the old run's final stats for the whole next playthrough
            # (seen in a Roadwarden run).  Ren'Py resets the store on a new game;
            # this history is ours to reset.
            _vnf_label_history = ()
            _vnf_visited_progress_nodes = ()
            _vnf_current_progress_node = None
            # The store clean before _start reset the engaged flag while
            # the agent's own setting (an attribute on vnf_player)
            # survived, so auto-advance was silently off after ending ->
            # New Game while state still reported it on.  The setting is
            # the agent's explicit choice: re-engage it.
            if getattr(vnf_player, "auto_advance", False) and not _vnf_runtime._vnf_auto_advance_active:
                _vnf_enable_auto_advance()
            game_name = getattr(renpy.config, "name", None)
            if game_name:
                try:
                    game_name = renpy.substitutions.substitute(_vnf_text(game_name))[0]
                except Exception:
                    game_name = _vnf_text(game_name)
            game_name = game_name or "Unknown"
            _vnf_client.push_event_sync(dict(
                type="game_started",
                game_name=game_name,
                version=getattr(renpy.config, "version", ""),
            ))
            _vnf_log("Game started: " + _vnf_text(game_name))

            # NOTE: We do NOT auto-enable auto-advance here.  The splash
            # screen and early game setup may still be running, and
            # auto-advancing would dismiss Pause() interactions and
            # cause the game to cycle.  Instead, the external client
            # should send the "auto_advance_on" command when it is
            # ready to start advancing dialogue.

    _vnf_start_callback = _vnf_observer_hook(_vnf_start_callback)
    # DDLC 6.99.12 also runs start_callbacks for each New Game.
    if hasattr(renpy.config, "start_callbacks"):
        _vnf_register_engine_callback("start_callbacks", _vnf_start_callback)

## ============================================================================
## Command Poller Screen -- runs as an overlay on every screen
## ============================================================================
##
## Commands (start, save, load, rollback, quit) are executed from a screen
## timer action.  This is essential because actions like Start() raise
## JumpOutException, which only propagates correctly when raised inside
## the screen / interaction event handling path -- NOT from
## interact_callbacks.
##
## The timer is CONDITIONAL: it only exists when a background thread has
## found a pending command.  This avoids the repeated restart_interaction()
## calls that a repeating timer would cause every poll cycle, which was
## the root cause of focus flickering in games like Slay the Princess.

init 999 python:
    def _vnf_observation_timer_action(callback):
        action = Function(callback)
        # 6.99.4 Function does not restart and forwards all kwargs to callback.
        # Later engines expose this flag; disable only their implicit restart.
        if hasattr(action, "update_screens"):
            action.update_screens = False
        return action

screen vnf_command_poller():
    zorder 999
    if (_vnf_pending_command_box[0] is not None
            and not _vnf_client.has_pending_critical_events()):
        if _vnf_runtime.pending_command_held is _vnf_pending_command_box[0]:
            # A held command (an agent action executing, a pending back, an
            # act waiting for its frame) would wait on the spent one-shot. A
            # distinct repeating timer retries without restarting the
            # interaction on each waiting tick.
            timer 0.05 action _vnf_observation_timer_action(_vnf_retry_pending_command) repeat True
        else:
            timer 0.01 action Function(_vnf_execute_pending_command)
    if _vnf_runtime._vnf_native_action_queue is not None:
        if ((_vnf_runtime._vnf_pending_click is not None
                and (_vnf_runtime._vnf_pending_click.get("_target_activation") is not None
                     or _vnf_runtime._vnf_pending_click.get("native_frame_deadline") is not None))
                or (_vnf_runtime.native_command_pending or {}).get("frame_deadline") is not None):
            # The initial one-shot is already spent when hover requeues a
            # click, or when a click or advance waits for a drawn frame. A
            # distinct repeating timer keeps frame/deadline checks alive
            # without restarting the interaction on each waiting tick.
            timer 0.05 action _vnf_observation_timer_action(_vnf_execute_native_action_once) repeat True
        else:
            timer 0.01 action Function(_vnf_execute_native_action_once)
    if vnf_player.enabled:
        timer 0.2 action _vnf_observation_timer_action(_vnf_poller_scrape_tick) repeat True
    if vnf_player.enabled and vnf_player.nvl_auto_scroll:
        # The scroll tick explicitly restarts only when it changes position.
        timer 0.1 action _vnf_observation_timer_action(_vnf_nvl_auto_scroll_tick) repeat True

## ============================================================================
## Screen overlay -- optional debug display showing bridge status
## ============================================================================

screen vnf_player_debug():
    zorder 1000
    if vnf_player.enabled and vnf_player.debug:
        frame:
            xalign 1.0
            yalign 0.0
            xpadding 8
            ypadding 4
            background "#00000088"
            has vbox spacing 2
            text "vnflight" size 12 color "#88ff88"
            text "Bridge: [vnf_player.bridge_url]" size 10 color "#aaaaaa"
            text "Auto-advance: [vnf_player.auto_advance]" size 10 color "#aaaaaa"
            text "Hybrid: [vnf_player.allow_user_override]" size 10 color "#aaaaaa"

init 999 python:
    # Use always_shown_screens for the command poller so it is active
    # at the main menu, game menu, and during gameplay — not just when
    # overlays are enabled.
    if not vnf_player.enabled:
        pass
    elif _vnf_is_renpy6:
        # Ren'Py 6.x: overlay_screens exists but the vnf_command_poller
        # screen doesn't work reliably as an overlay at the main menu.
        # Fall through to the periodic callback path below.
        pass
    elif hasattr(renpy.config, "always_shown_screens"):
        if "vnf_command_poller" not in renpy.config.always_shown_screens:
            renpy.config.always_shown_screens.append("vnf_command_poller")
    elif hasattr(renpy.config, "overlay_screens"):
        # Ren'Py 7.x without always_shown_screens.
        if "vnf_command_poller" not in renpy.config.overlay_screens:
            renpy.config.overlay_screens.append("vnf_command_poller")

    if _vnf_is_renpy6:
        # Ren'Py 6.x: overlay_functions cannot show_screen reliably.
        # Keep engine delivery periodic; raw-socket workers acquire independently.
        _vnf_6x_last_poll = _VNF_NATIVE_LIST_TYPE([0.0])
        def _vnf_6x_poll_and_execute():
            # Acquisition belongs to bounded workers. Keep native delivery in
            # this tested event-loop callback, including the critical barrier.
            if (not vnf_player.enabled or not _vnf_client
                    or not _vnf_client.slot_id or _vnf_client._closed):
                return
            if not _vnf_command_poll_stop:
                _vnf_start_poll_worker("command")
            if not _vnf_client.has_pending_critical_events():
                _vnf_execute_pending_command()
        _vnf_6x_poll_and_execute = _vnf_install_hook(_vnf_6x_poll_and_execute, kind="executor")
        _vnf_execute_native_action_once = _vnf_install_hook(_vnf_execute_native_action_once, kind="executor")
        _vnf_register_engine_callback("periodic_callbacks", _vnf_6x_poll_and_execute)
        _vnf_register_engine_callback("periodic_callbacks", _vnf_execute_native_action_once)

        # Screen scraping + context detection as periodic callbacks.
        # On 7.x/8.x these run via interact_callbacks or the overlay screen,
        # but on 6.x we use periodic callbacks instead.
        _vnf_6x_scrape_last = _VNF_NATIVE_LIST_TYPE([None])
        def _vnf_6x_scrape_tick():
            _now = _vnf_clock()
            if _vnf_6x_scrape_last[0] is not None and _now - _vnf_6x_scrape_last[0] < 0.3:
                return
            _vnf_6x_scrape_last[0] = _now
            try:
                _vnf_scrape_visible_screens()
            except Exception:
                pass

        _vnf_6x_ctx_last = _VNF_NATIVE_LIST_TYPE([None])
        def _vnf_6x_context_tick():
            _now = _vnf_clock()
            if _vnf_6x_ctx_last[0] is not None and _now - _vnf_6x_ctx_last[0] < 0.5:
                return
            _vnf_6x_ctx_last[0] = _now
            try:
                _vnf_detect_context()
            except Exception:
                pass

        _vnf_6x_scrape_tick = _vnf_observer_hook(_vnf_6x_scrape_tick)
        _vnf_6x_context_tick = _vnf_observer_hook(_vnf_6x_context_tick)
        _vnf_register_engine_callback("periodic_callbacks", _vnf_6x_scrape_tick)
        _vnf_register_engine_callback("periodic_callbacks", _vnf_6x_context_tick)
        _vnf_register_engine_callback("periodic_callbacks", _vnf_safe_periodic(_vnf_nvl_auto_scroll_tick))
        _vnf_log("Ren'Py 6.x: registered periodic polling, scraping, context.")

    def _vnf_overlay():
        if not vnf_player.enabled:
            return
        # ``always_shown_screens`` is the primary registration path, but a
        # modern Ren'Py main menu can finish its first interaction without
        # instantiating a screen appended during init.  The command worker
        # then holds its first command while the missing screen cannot drain
        # its native-action queue, run timer dispatch, or scrape visible screens.
        # Overlay functions run while that interaction is assembled, so make
        # the registration self-healing and idempotent here as well.
        if renpy.get_screen("vnf_command_poller") is None:
            renpy.exports.show_screen("vnf_command_poller")
        if vnf_player.debug:
            renpy.exports.show_screen("vnf_player_debug")

    _vnf_overlay = _vnf_observer_hook(_vnf_overlay)
    if not _vnf_is_renpy6:
        _vnf_register_engine_callback("overlay_functions", _vnf_overlay)

    # The latest init point the shim has: an isolated launch leaves out the
    # save locations the game added in its own init.
    _vnf_isolate_save_locations()
