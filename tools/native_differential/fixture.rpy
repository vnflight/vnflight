# Owned differential fixture. Input uses native dispatch; drag_disable alone
# invokes the local operator disable hook at the declared callback boundary.
init -10001 python:
    import os as nd_path_os
    # Probe files belong to the source fixture, even in a private SDK shell.
    nd_probe_root = nd_path_os.environ.get('OWNED_DIFFERENTIAL_ROOT') or nd_path_os.path.dirname(nd_path_os.path.dirname(renpy.loader.transfn('nd_fixture.rpy')))

init -995 python:
    import os as nd_os
    import json as nd_json
    config.save_directory = None
    # Script-level renpy is renpy.exports; safe-mode startup reads the engine module.
    import renpy as _owned_engine
    _owned_engine.safe_mode_checked = True

init 999 python:
    import renpy.test.testmouse as nd_mouse
    import renpy.test.testkey as nd_key
    import sys as nd_sys
    with open(nd_probe_root + '/driver.json') as nd_stream:
        nd_options = nd_json.load(nd_stream)
        nd_driver = nd_options['driver']
    # Startup graphics benchmarking is outside this owned interaction oracle.
    # Apply equally to native/CLI/MCP; keep rendering and SDK screens intact.
    config.performance_test = False
    config.save_directory = None
    nd_cases = ['key_precedence', 'slider_integer']
    if renpy.version_tuple[0] >= 7:
        nd_cases.append('slider_step')
    nd_cases.append('drag_other')
    if nd_options.get('case'):
        nd_cases = [nd_options['case']]
    nd_records = []
    nd_current = None
    nd_tick_index = 0
    nd_value = 10
    nd_bar = None
    nd_group = None
    nd_lifecycle_fired = False
    nd_release_action = Return('slider_done')
    nd_release_properties = {'released': nd_release_action} if renpy.version_tuple[0] >= 7 else {}

    def nd_code(method):
        function = getattr(method, '__func__', getattr(method, 'im_func', method))
        return getattr(function, '__code__', getattr(function, 'func_code', None))

    nd_release_code = nd_code(nd_release_action.__call__)
    nd_button_event_code = nd_code(renpy.display.behavior.Button.event)
    nd_adjustment_change_code = nd_code(renpy.display.behavior.Adjustment.change)

    def nd_control_key(symbol, up=False, attempt=None):
        # Testkey's spelling changed (RETURN vs K_RETURN), and SDK6 Escape's
        # unicode table is broken. For these non-text control keys use the
        # engine's tagged event helper with the same SDL fields as testkey.
        import pygame as native_pygame
        code = getattr(native_pygame, 'K_' + symbol)
        fields = dict(key=code, scancode=code, mod=0, repeat=False)
        if attempt is not None:
            fields['nd_attempt'] = attempt
        if not up:
            fields['unicode'] = None
        nd_mouse.post(native_pygame.KEYUP if up else native_pygame.KEYDOWN, **fields)

    def nd_profile(frame, event, returned):
        if (nd_current is not None and nd_driver == 'native'
                and nd_current['case'].startswith('nvl_')):
            nd_nvl_input_profile(frame, event, returned)
        if event != 'return' or nd_current is None:
            return
        owner = frame.f_locals.get('self')
        if (nd_current['case'].startswith('nvl_')
                and frame.f_code is nd_adjustment_change_code):
            viewport = nd_nvl_viewport()
            if viewport is not None and owner is viewport.yadjustment:
                # The same native scroll boundary drives both sides. A fast
                # choice can otherwise finish before the screen timer notices
                # its pre-scroll, leaving the lifecycle stimulus untested.
                nd_nvl_sample()
        if nd_current['case'] == 'skip_policy' and frame.f_code is nd_code(Skip.__call__):
            nd_current.setdefault('skip_calls', []).append([nd_skip_phase, config.skipping])
            nd_write()
        if (nd_driver == 'native' and nd_current['case'].startswith('nvl_')
                and frame.f_code is nd_button_event_code and returned is not None):
            ev = frame.f_locals['ev']
            nd_current.setdefault('native_activations', []).append(dict(
                value=returned, test_event=getattr(ev, 'test', False),
                key=getattr(ev, 'key', None), eventnames=getattr(ev, 'eventnames', None),
                controller=getattr(ev, 'controller', None), phase=nd_nvl_click_phase))
            nd_write()
        if nd_current['case'] in ('key_precedence', 'disabled_containment') and frame.f_code is nd_release_code:
            nd_current['events'].append(['key', owner.value])
            nd_write()
            return
        if not nd_current['case'].startswith('slider'):
            return
        if nd_bar is not None and owner is nd_bar and frame.f_code is nd_code(nd_bar.changed):
            nd_current['events'].append(['changed', nd_value])
            nd_write()
        elif owner is nd_release_action and frame.f_code is nd_release_code:
            nd_current['events'].append(['released', nd_value])
            nd_write()

    def nd_write():
        with open(nd_probe_root + '/marks.json', 'w') as stream:
            nd_json.dump(dict(version=renpy.version_only, driver=nd_options.get('observer_driver', nd_driver),
                shim_present=hasattr(renpy.store, '_VNFLIGHT_SHIM_PROTOCOL_VERSION'),
                profile_restored=nd_sys.getprofile() is None,
                cases=nd_records), stream)

    def nd_initialize_display():
        # SDK6 menu autosave can call get_screenshot/start from its worker
        # before the first interaction. Initialize through the main-thread
        # engine path first; do not disable autosave or alter case input.
        autosave = config.autosave_on_choice
        assert nd_current is None and nd_sys.getprofile() is None
        renpy.pause(0.01, hard=True)
        assert config.autosave_on_choice == autosave
        assert renpy.get_renderer_info()['renderer']

    def nd_begin(case):
        global nd_current, nd_tick_index, nd_value, nd_bar, nd_group, nd_lifecycle_fired
        nd_current = dict(case=case, events=[], complete=False)
        nd_records.append(nd_current)
        nd_tick_index = 0
        nd_value = 10
        nd_lifecycle_fired = False
        if case == 'binding_retarget':
            # Keep a previous run's pointer from hovering before publication.
            nd_mouse.move_mouse(700, 500)
        if case.startswith('drag_') and case != 'drag_other':
            nd_build_group()
        if case.startswith('slider'):
            options = dict(step=5, force_step=True) if case == 'slider_step' else {}
            nd_bar = FieldValue(renpy.store, 'nd_value', 100, **options)
        nd_write()

    def nd_dragged(drags, drop):
        nd_current['events'].append(['dragged', [d.drag_name for d in drags], getattr(drop, 'drag_name', None)])
        nd_current['position'] = [drags[0].x, drags[0].y]
        nd_write()
        if nd_current['case'] == 'drag_disable':
            # The native baseline has no shim to disable. Both paths reach
            # this exact native release callback and return the same value.
            if nd_driver != 'native':
                renpy.store._vnf_set_config_key('enabled', False, remote=False)
            return 'drag_disabled_done'
        return None

    def nd_build_group():
        global nd_group
        dd = renpy.display.dragdrop
        gem = dd.Drag(Solid('#ffcc00', xysize=(80,80)), drag_name='Gem',
            xpos=100, ypos=100, draggable=True, droppable=False, dragged=nd_dragged)
        socket = dd.Drag(Solid('#4080ff', xysize=(40,40)), drag_name='Socket',
            xpos=500, ypos=100, draggable=False, droppable=True, dropped=nd_dropped)
        other = dd.Drag(Solid('#8040ff', xysize=(120,120)), drag_name='Other socket',
            xpos=460, ypos=60, draggable=False, droppable=True, dropped=nd_dropped)
        nd_group = dd.DragGroup(gem, socket, other)

    def nd_lifecycle_tick():
        global nd_lifecycle_fired
        if nd_current is None or nd_current['complete'] or nd_lifecycle_fired:
            return
        case = nd_current['case']
        if case not in ('drag_restart', 'drag_rebuild', 'drag_cancel'):
            return
        grab = renpy.display.focus.get_grab()
        if getattr(grab, 'drag_name', None) != 'Gem' or grab.x < 200:
            return
        nd_lifecycle_fired = True
        nd_current['stimulus'] = case
        nd_write()
        if case == 'drag_rebuild':
            nd_build_group()
        if case == 'drag_cancel':
            renpy.end_interaction('drag_cancelled')
        else:
            renpy.restart_interaction()

    config.periodic_callbacks.append(nd_lifecycle_tick)

    def nd_dropped(drop, drags):
        nd_current['events'].append(['dropped', [d.drag_name for d in drags], drop.drag_name])
        nd_write()
        return 'drag_done'

    def nd_finish(value):
        nd_current['pointer_clean'] = (renpy.display.focus.get_grab() is None
            and not any(nd_mouse.mouse_buttons))
        nd_current.update(complete=True, returned=value,
            quick_menu_present=renpy.get_screen('quick_menu') is not None)
        nd_write()

    def nd_native_tick():
        global nd_tick_index
        nd_tick_index += 1
        # Leave several rendered frames before starting. Each gesture phase has
        # its own timer tick, through the SDK test input API only.
        i = nd_tick_index - 8
        case = nd_current['case']
        if i == 0:
            nd_current['quick_menu_present'] = renpy.get_screen('quick_menu') is not None
            nd_write()
        if case in ('key_precedence', 'disabled_containment', 'save_isolation'):
            if i == 0: nd_key.down(None, 'g')
            if i == 1: nd_key.up(None, 'g')
        elif case.startswith('hover_'):
            pass  # Driven by a context-aware periodic observer across menus.
        elif case.startswith('nvl_'):
            if i >= 0: nd_nvl_native_tick()
        elif case.startswith('slider'):
            if i == 0: nd_mouse.move_mouse(456, 216)
            if i == 1: nd_mouse.press_mouse(1)
            if i == 3: nd_mouse.release_mouse(1)
            if renpy.version_tuple[0] == 6:
                if i == 5: nd_mouse.move_mouse(250, 325)
                if i == 6: nd_mouse.press_mouse(1)
                if i == 8: nd_mouse.release_mouse(1)
        elif case.startswith('drag_'):
            if i == 0: nd_mouse.move_mouse(140, 140)
            if i == 1: nd_mouse.press_mouse(1)
            if 2 <= i <= 9: nd_mouse.move_mouse(140 + (i-1)*47.5, 140 - (i-1)*2.5)
            if i == 10: nd_mouse.release_mouse(1)
            if case == 'drag_rebuild':
                if i == 16: nd_mouse.move_mouse(250,375)
                if i == 17: nd_mouse.press_mouse(1)
                if i == 18: nd_mouse.release_mouse(1)

screen nd_native_driver():
    zorder 1000
    timer .08 repeat True action nd_native_tick

screen nd_low():
    zorder 0
    key 'K_g' action Return('low')

screen nd_keys():
    zorder 10
    text 'Differential key precedence' pos (100, 100)
    key 'K_g' action Return('top_first')
    key 'K_g' action Return('top_last')

screen nd_slider():
    text 'Differential gameplay slider' pos (100, 100)
    bar:
        id 'generator'
        value nd_bar
        pos (200, 200)
        xysize (400, 32)
        left_bar Solid('#408040')
        right_bar Solid('#404040')
        thumb None
        thumb_shadow None
        thumb_offset 0
        left_gutter 0
        right_gutter 0
        properties nd_release_properties
    if renpy.version_tuple[0] == 6:
        textbutton 'Confirm slider' pos (200, 300) xysize (200, 50) action Return('slider_done')

screen nd_drags():
    text 'Differential drag computed target' pos (100, 300)
    draggroup:
        drag:
            id 'gem'
            drag_name 'Gem'
            xpos 100 ypos 100
            draggable True droppable False
            dragged nd_dragged
            add Solid('#ffcc00', xysize=(80, 80))
        drag:
            id 'socket'
            drag_name 'Socket'
            xpos 500 ypos 100
            draggable False droppable True
            dropped nd_dropped
            add Solid('#4080ff', xysize=(40, 40))
        drag:
            id 'other'
            drag_name 'Other socket'
            xpos 460 ypos 60
            draggable False droppable True
            dropped nd_dropped
            add Solid('#8040ff', xysize=(120, 120))

screen nd_lifecycle_drags():
    add nd_group
    textbutton 'Finish lifecycle probe' pos (100,350) action Return('drag_rebuilt')

screen nd_complete():
    textbutton 'Differential complete' pos (100, 100) action Return('finished')

label main_menu:
    if nd_options.get('case') == 'input_covered_masked':
        call screen main_menu
    return

label start:
    $ nd_initialize_display()
    $ quick_menu = True
    show screen quick_menu
    python:
        # The driver owns every selection, including single-button
        # handoffs. The final screen must remain open for observation.
        if getattr(getattr(renpy.store, "vnf_player", None), "enabled", False):
            vnf_player.auto_skip_single_choice = False
        nd_previous_profile = nd_sys.getprofile()
        assert nd_previous_profile is None
        # Drag witnesses are recorded directly by their fixture callbacks.
        # Keep the observer for every mixed/default or non-drag selection.
        nd_drag_only = bool(nd_cases) and all(case.startswith('drag_') for case in nd_cases)
        if not nd_drag_only:
            nd_sys.setprofile(nd_profile)
        for nd_case in nd_cases:
            nd_begin(nd_case)
            if nd_driver == 'native':
                renpy.show_screen('nd_native_driver')
            if nd_case in ('key_precedence', 'disabled_containment'):
                renpy.show_screen('nd_low')
                nd_result = renpy.call_screen('nd_keys')
                renpy.hide_screen('nd_low')
            elif nd_case.startswith('hover_'):
                if nd_driver != 'native':
                    # This compares hover retirement after an unassisted child
                    # return. A held decision timer would require a new child
                    # act and change that stimulus; timer holds have their own
                    # native fixture.
                    vnf_player.timed_choices = 'real_time'
                    vnf_player.timer_start = 'shown'
                    nd_current['timer_policy'] = dict(
                        mode=vnf_player.timed_choices, start=vnf_player.timer_start)
                nd_hover_parent = renpy.game.context()
                _game_menu_screen = 'nd_hover_child'
                nd_result = renpy.call_screen('nd_hover_parent_screen')
                nd_current['events'] = [['hovered', nd_hovered], ['unhovered', nd_unhovered], ['selected', nd_selected], ['child_seen', nd_hover_child_seen]]
            elif nd_case.startswith('nvl_'):
                if nd_driver != 'native':
                    # The observer must sample disappearance/rebuild without
                    # requiring an extra act during the scrolling comparison.
                    vnf_player.timed_choices = 'real_time'
                    vnf_player.timer_start = 'shown'
                    vnf_player.auto_advance = False
                    vnf_player.nvl_auto_scroll = True
                    vnf_player.nvl_auto_scroll_delay = 4.0
                    vnf_player.nvl_auto_scroll_speed = 0
                    vnf_player.choice_delay_speed_scroll = 0
                    vnf_player.choice_delay_speed_no_scroll = 0
                    nd_nvl_wait_for_stimulus()
                nd_result = renpy.display_menu([('Owned choice %d' % n, n) for n in range(1, 12)], screen='nvl')
            elif nd_case.startswith('slider'):
                nd_result = renpy.call_screen('nd_slider')
            elif nd_case == 'binding_retarget':
                nd_result = renpy.call_screen('nd_guard_retarget')
            elif nd_case == 'skip_policy':
                nd_skip_setup()
                nd_result = renpy.call_screen('nd_skip_probe')
            elif nd_case == 'save_isolation':
                with open(nd_probe_root + '/multipersistent-evidence.json') as stream:
                    mp_evidence = nd_json.load(stream)
                nd_current['events'] = [['isolated', mp_evidence['isolated']],
                    ['exists', mp_evidence['exists']], ['count', mp_evidence['count']]]
                nd_result = renpy.call_screen('nd_mp_probe')
            elif nd_case == 'preference_refusal':
                nd_guard_before = None
                nd_result = renpy.call_screen('nd_guard_preference')
            elif nd_case == 'input_covered_masked':
                nd_input_parent = renpy.game.context()
                nd_current['mask_supported'] = renpy.version_tuple[0] >= 7
                nd_mask_options = {'mask': '*'} if nd_current['mask_supported'] else {}
                with nd_input_render_scope():
                    nd_secret = renpy.input('Owned password?', default='default-secret', **nd_mask_options)
                    nd_input_completed += 1
                    nd_current['events'].append(['password', nd_secret == 'submitted-secret'])
                    nd_next = renpy.input('Owned next name?')
                    nd_input_completed += 1
                    nd_current['events'].append(['next', nd_next == 'next'])
                with open(nd_probe_root + '/input-main-menu.json') as stream:
                    nd_current['main_menu_seen'] = nd_json.load(stream)['main_menu_seen']
                nd_current['preferences_seen'] = nd_input_prefs_seen
                nd_current['input_completions'] = nd_input_completed
                nd_result = 'input_done'
            elif nd_case == 'drag_other':
                nd_result = renpy.call_screen('nd_drags')
            else:
                nd_result = renpy.call_screen('nd_lifecycle_drags')
            renpy.hide_screen('nd_native_driver')
            if nd_driver == 'native':
                nd_key.up(None, 'g')
                if nd_case.startswith('nvl_'):
                    nd_control_key('RETURN', up=True)
                nd_mouse.reset()
            if nd_case.startswith('drag_'):
                renpy.pause(.2, hard=True)
            nd_finish(nd_result)
        if not nd_drag_only:
            nd_sys.setprofile(nd_previous_profile)
        if nd_options.get('case') == 'disabled_containment':
            nd_current['shim_enabled'] = bool(getattr(getattr(renpy.store, 'vnf_player', None), 'enabled', False))
            nd_current['preferences'] = {name: getattr(_preferences, name, None)
                for name in ('text_cps', 'afm_time', 'afm_enable', 'skip_unseen', 'transitions')}
            nd_current['save_directory_preserved'] = (nd_os.path.normcase(nd_os.path.normpath(config.savedir)) ==
                nd_os.path.normcase(nd_os.path.join(nd_probe_root, 'private-saves')))
            renpy.save('owned-containment')
            persistent.nd_owned_containment = True
            renpy.save_persistent()
            nd_current['saved'] = renpy.can_load('owned-containment')
        nd_write()
    call screen nd_complete
