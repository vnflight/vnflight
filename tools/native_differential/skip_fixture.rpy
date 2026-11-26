# Owned native/public-command oracle. No game sources or direct Action calls.
init 1000 python:
    nd_skip_phase = 0
    nd_skip_tick_index = 0

    def nd_skip_write():
        with open(nd_probe_root + '/skip-evidence.json', 'w') as stream:
            nd_json.dump(dict(phase=nd_skip_phase, skipping=config.skipping,
                sensitive=Skip().get_sensitive(), allow=config.allow_skipping,
                store_skipping=store._skipping, main_menu=main_menu), stream)

    def nd_skip_setup():
        config.allow_skipping = nd_skip_phase != 0
        store._skipping = nd_skip_phase != 1
        _preferences.skip_unseen = nd_skip_phase != 2
        nd_skip_write()
        renpy.restart_interaction()

    def nd_skip_tick():
        global nd_skip_tick_index, nd_skip_phase
        if nd_current is None or nd_current['case'] != 'skip_policy' or nd_current['complete']:
            return
        nd_skip_tick_index += 1
        if nd_driver == 'native':
            if nd_skip_tick_index == 5:
                nd_mouse.move_mouse(600, 400)
            elif nd_skip_tick_index == 10:
                nd_mouse.move_mouse(250, 125)
            elif nd_skip_tick_index == 12:
                nd_mouse.press_mouse(1)
            elif nd_skip_tick_index == 14:
                nd_mouse.release_mouse(1)
            if nd_skip_tick_index < 24:
                return
        elif not nd_os.path.exists(nd_probe_root + '/skip-sample-' + str(nd_skip_phase)):
            return
        nd_current['events'].append(['skipping', config.skipping])
        nd_current.setdefault('phase_facts', []).append(dict(sensitive=Skip().get_sensitive(),
            allow=config.allow_skipping, store_skipping=store._skipping, main_menu=main_menu))
        nd_skip_phase += 1
        nd_skip_tick_index = 0
        nd_skip_write()
        if nd_skip_phase == 5:
            renpy.end_interaction('skip_done')
        else:
            nd_skip_setup()

    config.periodic_callbacks.append(nd_skip_tick)

screen nd_skip_probe():
    textbutton 'Native skip':
        pos (100,100) xysize (300,50)
        action Skip()
