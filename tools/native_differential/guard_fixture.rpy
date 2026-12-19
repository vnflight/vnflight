# Owned policy fixtures adapted from the timer_rebinds_button and
# input_preference_slider cases. Native input never calls an action directly.
init 1000 python:
    import collections as nd_guard_collections
    nd_guard_item_type = nd_guard_collections.namedtuple('OwnedGuardItem', 'name')
    nd_guard_item = nd_guard_item_type('Potion')
    nd_guard_used = []
    nd_guard_before = None
    nd_guard_rebound = False
    nd_guard_native_phase = 0

    def nd_guard_write():
        widget = renpy.get_widget('nd_guard_retarget', 'use_item')
        action = getattr(widget, 'action', None) or getattr(widget, 'clicked', None)
        args = getattr(action, 'args', ())
        rendered_item = getattr(args[0], 'name', None) if args else None
        with open(nd_probe_root + '/guard-evidence.json', 'w') as stream:
            nd_json.dump(dict(item=nd_guard_item.name, rebound=nd_guard_rebound,
                rendered_item=rendered_item, widget_type=type(widget).__name__, action_type=type(action).__name__,
                used=list(nd_guard_used), preference_before=nd_guard_before,
                preference_now=_preferences.text_cps), stream)

    def nd_guard_use(item):
        nd_guard_used.append(item.name)
        nd_current['events'].append(['used', item.name])
        nd_guard_write()
        return 'used_' + item.name

    nd_guard_action = Function(nd_guard_use, nd_guard_item)

    def nd_guard_rebind():
        global nd_guard_item, nd_guard_rebound
        if nd_guard_rebound:
            return
        # Native hover happens after the public numbered decision is admitted.
        # Replace a declared Function argument without rebuilding the screen or
        # changing any row/label/order. Only binding validation can refuse this.
        nd_guard_item = nd_guard_item_type('Herb')
        nd_guard_action.args = (nd_guard_item,)
        nd_guard_rebound = True
        nd_current['events'].append(['rebound', 'Herb'])
        nd_guard_write()

    def nd_guard_arm():
        global nd_guard_before
        nd_guard_before = _preferences.text_cps
        nd_guard_write()

    def nd_guard_done():
        assert nd_guard_before is not None, 'Preference probe was not armed'
        nd_current['events'].append(['preference_unchanged', _preferences.text_cps == nd_guard_before])
        nd_guard_write()
        return 'preference_done'

    def nd_guard_tick():
        global nd_guard_native_phase
        if nd_current is None or nd_current['complete'] or nd_current['case'] not in ('binding_retarget', 'preference_refusal'):
            return
        nd_guard_write()
        if nd_driver != 'native':
            return
        # Native input hovers the same button, then clicks its rebound action.
        nd_guard_native_phase += 1
        if nd_guard_native_phase == 10:
            nd_mouse.move_mouse(250, 125 if nd_current['case'] == 'binding_retarget' else 395)
        elif nd_guard_native_phase == 11:
            nd_mouse.press_mouse(1)
        elif nd_guard_native_phase == 13:
            nd_mouse.release_mouse(1)
        elif nd_current['case'] == 'preference_refusal':
            if nd_guard_native_phase == 20:
                nd_mouse.move_mouse(250, 325)
            elif nd_guard_native_phase == 21:
                nd_mouse.press_mouse(1)
            elif nd_guard_native_phase == 23:
                nd_mouse.release_mouse(1)

    config.periodic_callbacks.append(nd_guard_tick)

screen nd_guard_retarget():
    button:
        pos (100,100) xysize (300,50)
        id 'use_item'
        action nd_guard_action
        hovered Function(nd_guard_rebind)
        text 'Use item'

screen nd_guard_preference():
    # The bar is named by the layout rule: its label directly before it in a box.
    vbox pos (100,100) spacing 20:
        text 'Protected text speed'
        bar:
            id 'protected_text_speed'
            value FieldValue(_preferences, 'text_cps', 100)
            xysize (400,32)
    textbutton 'Finish preference probe' pos (100,300) xysize (300,50):
        action Function(nd_guard_done)
    textbutton 'Arm preference probe' pos (100,370) xysize (400,50):
        action Function(nd_guard_arm)
