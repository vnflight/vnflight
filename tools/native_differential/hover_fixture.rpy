# Owned context-lifecycle fixture. Menus close themselves through native events.
init 1000 python:
    import time as nd_hover_time
    nd_hovered = 0
    nd_unhovered = 0
    nd_selected = 0
    nd_hover_parent = None
    nd_hover_started = 0
    nd_hover_child_seen = False
    nd_hover_returned = False
    nd_hover_esc_sent = False
    nd_hover_native_phase = 0
    nd_hover_return_ticks = 0

    def nd_hover_enter():
        global nd_hovered
        nd_hovered += 1

    def nd_hover_leave():
        global nd_unhovered
        nd_unhovered += 1

    def nd_hover_select():
        global nd_selected, nd_hover_started
        nd_selected += 1
        nd_hover_started = nd_hover_time.time()

    def nd_hover_tick():
        global nd_hover_child_seen, nd_hover_returned, nd_hover_esc_sent
        if nd_current is None or nd_current['complete'] or not nd_current['case'].startswith('hover_') or nd_hover_parent is None:
            return
        current = renpy.game.context()
        if current is not nd_hover_parent:
            nd_hover_child_seen = True
        elif nd_hover_child_seen and not nd_hover_returned:
            nd_hover_returned = True
            renpy.restart_interaction()
        if nd_current['case'] == 'hover_escape' and nd_selected and not nd_hover_esc_sent and nd_hover_time.time() - nd_hover_started > .7:
            nd_hover_esc_sent = True
            nd_control_key('ESCAPE')
            nd_control_key('ESCAPE', up=True)
        if nd_driver == 'native' and current is nd_hover_parent and renpy.get_screen('nd_hover_parent_screen') is not None:
            nd_hover_native_tick()
        with open(nd_probe_root + '/hover-evidence.json', 'w') as stream:
            nd_json.dump(dict(hovered=nd_hovered, unhovered=nd_unhovered, selected=nd_selected,
                child_seen=nd_hover_child_seen, returned=nd_hover_returned, phase=nd_hover_native_phase, focus=[dict(x=f.x,y=f.y,w=f.w,h=f.h,value=str(getattr(getattr(f.widget,'action',None),'value',None))) for f in renpy.display.focus.focus_list]), stream)

    config.periodic_callbacks.append(nd_hover_tick)

    def nd_hover_native_tick():
        global nd_hover_native_phase, nd_hover_return_ticks
        phase = nd_hover_native_phase
        if phase == 0: nd_mouse.move_mouse(250, 125)
        elif phase == 1: nd_mouse.press_mouse(1)
        elif phase == 2: nd_mouse.release_mouse(1)
        elif phase == 3:
            if nd_current['case'] != 'hover_escape': nd_mouse.move_mouse(250, 225)
        elif phase == 4:
            if nd_current['case'] != 'hover_escape': nd_mouse.press_mouse(1)
        elif phase == 5:
            if nd_current['case'] != 'hover_escape': nd_mouse.release_mouse(1)
        elif phase == 6:
            if not nd_hover_returned: return
            nd_hover_return_ticks += 1
            if nd_hover_return_ticks < 15: return
            targets = [f for f in renpy.display.focus.focus_list if getattr(getattr(f.widget, 'action', None), 'value', None) == 'hover_done' and f.x is not None]
            if len(targets) != 1: return
            f = targets[0]
            nd_mouse.move_mouse(f.x + f.w/2, f.y + f.h/2)
        elif phase == 7: nd_mouse.press_mouse(1)
        elif phase == 8: nd_mouse.release_mouse(1)
        nd_hover_native_phase += 1

screen nd_hover_parent_screen():
    textbutton 'Sword' pos (100,100) xysize (300,50):
        action Function(nd_hover_select, _update_screens=False)
        hovered Function(nd_hover_enter, _update_screens=False)
        unhovered Function(nd_hover_leave, _update_screens=False)
    textbutton 'Open nested menu' pos (100,200) xysize (300,50):
        if nd_current['case'] == 'hover_compound':
            action [Function(renpy.restart_interaction), ShowMenu('nd_hover_child')]
        else:
            action Function(renpy.call_in_new_context, 'nd_hover_nested')
    if nd_hover_returned:
        textbutton 'Finish hover probe' pos (100,300) xysize (300,50) action Return('hover_done')

screen nd_hover_child():
    tag menu
    modal True
    text 'Native child context' pos (100,100)
    timer .5 action Return()

label nd_hover_nested:
    call screen nd_hover_child
    return
