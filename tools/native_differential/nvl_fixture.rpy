# Owned NVL lifecycle oracle: fresh native Adjustments, never a shared one.
init offset = 500
init 1000 python:
    nd_nvl_visible = True
    nd_nvl_phase = 'initial'
    nd_nvl_width = 800
    nd_nvl_frames = 0
    nd_nvl_old_adjustment = None
    nd_nvl_old_viewport = None
    nd_nvl_evidence = []
    nd_nvl_click_phase = 0
    nd_nvl_settle_ticks = 0
    nd_nvl_input_attempt = None
    nd_nvl_sample_timer_action = None

    def nd_nvl_input_record(event):
        nd_current.setdefault('native_input_ledger', []).append(dict(
            event=event, attempt=nd_nvl_input_attempt['token']))
        nd_write()

    def nd_nvl_input_profile(frame, event, returned):
        attempt = nd_nvl_input_attempt
        if attempt is None:
            return
        if frame.f_code is nd_code(renpy.ui.ChoiceReturn.__call__) and event == 'call':
            # Even an action that raises or returns None forbids a resend.
            attempt['action_calls'] += 1
        if frame.f_code is nd_code(renpy.display.behavior.run) and event == 'call':
            # SDK6 calls the first argument var; newer engines call it action.
            parameters = frame.f_code.co_varnames
            action = frame.f_locals.get(parameters[0], frame) if parameters else frame
            # Only this fixture's exact sampler is observational. Other timers
            # and non-returning game actions must still prohibit a resend.
            if action is None or action is nd_nvl_sample_timer_action:
                return
            caller = frame.f_back
            while caller is not None:
                ev = caller.f_locals.get('ev')
                if getattr(ev, 'nd_attempt', None) == attempt['token']:
                    # Chrome can run a non-returning action after focus moves.
                    # That is not nonexecution, even if no choice returned.
                    attempt['native_action_calls'] += 1
                    nd_nvl_input_record('native_action_dispatch')
                    break
                caller = caller.f_back
        if frame.f_code is not nd_button_event_code:
            return
        ev = frame.f_locals.get('ev')
        if (getattr(ev, 'nd_attempt', None) != attempt['token']
                or not getattr(ev, 'test', False)):
            return
        owner = frame.f_locals.get('self')
        if owner is not attempt['widget'] or owner.action is not attempt['action']:
            return
        if event == 'call':
            attempt['button_calls'] += 1
            nd_nvl_input_record('button_dispatch')
        elif event == 'return' and returned is None:
            attempt['button_none'] += 1
            nd_nvl_input_record('button_returned_none')

    def nd_nvl_key_handler(ev):
        # The engine calls this only after the entire root widget returned
        # None. Record completion only on a normal return, never an exception.
        result = nd_nvl_original_key_handler(ev)
        attempt = nd_nvl_input_attempt
        if (attempt is not None and getattr(ev, 'nd_attempt', None) == attempt['token']
                and getattr(ev, 'test', False) and result is None):
            attempt['dispatch_finished'] = True
            nd_nvl_input_record('dispatch_finished')
        return result

    if nd_driver == 'native':
        nd_nvl_original_key_handler = renpy.display.focus.key_handler
        renpy.display.focus.key_handler = nd_nvl_key_handler

    def nd_nvl_wait_for_stimulus():
        # Pacing begins at admission, so a late first highlight can otherwise
        # scroll and finish before the requested redraw is observed. Hold only
        # the public choice delay until the same rebuild the native driver
        # waits for. The shim's transient viewport deadline remains unchanged.
        vnf_player.choice_delay_offset_scroll = 60.0
        vnf_player.choice_delay_offset_no_scroll = 60.0

    def nd_nvl_viewport():
        for focus in renpy.display.focus.focus_list:
            if type(focus.widget) is renpy.display.viewport.Viewport:
                return focus.widget
        return None

    def nd_nvl_get_sample_action():
        global nd_nvl_sample_timer_action
        if nd_nvl_sample_timer_action is None:
            nd_nvl_sample_timer_action = Function(nd_nvl_sample, _update_screens=False)
        return nd_nvl_sample_timer_action

    def nd_nvl_sample():
        global nd_nvl_visible, nd_nvl_phase, nd_nvl_width, nd_nvl_frames, nd_nvl_old_adjustment, nd_nvl_old_viewport
        if nd_current is None or not nd_current['case'].startswith('nvl_') or nd_current['complete']:
            return
        vp = nd_nvl_viewport()
        if nd_nvl_phase == 'initial' and vp is not None:
            adj = vp.yadjustment
            if adj.range > 500 and adj.value < adj.range - 5:
                nd_nvl_old_adjustment = adj
                nd_nvl_old_viewport = vp
                nd_nvl_evidence.append(dict(event='scroll', value=adj.value, range=adj.range, page=adj.page))
                nd_nvl_phase = 'changed'
                if nd_current['case'] == 'nvl_transform_rebuild':
                    nd_nvl_width = 801
                else:
                    nd_nvl_visible = False
                nd_current['events'].append(['stimulus', nd_current['case']])
                renpy.restart_interaction()
        elif nd_nvl_phase == 'changed':
            if nd_current['case'] == 'nvl_transform_rebuild':
                if vp is not None and vp is not nd_nvl_old_viewport:
                    nd_nvl_phase = 'restored'
                    nd_nvl_evidence.append(dict(event='rebuilt', fresh_widget=True, fresh_adjustment=vp.yadjustment is not nd_nvl_old_adjustment))
            elif vp is None:
                nd_nvl_frames += 1
                if nd_nvl_frames >= 2:
                    nd_nvl_evidence.append(dict(event='absent', frames=nd_nvl_frames))
                    nd_nvl_visible = True
                    nd_nvl_phase = 'returning'
                    renpy.restart_interaction()
        elif nd_nvl_phase == 'returning' and vp is not None:
            nd_nvl_phase = 'restored'
            nd_nvl_evidence.append(dict(event='rebuilt', fresh_adjustment=vp.yadjustment is not nd_nvl_old_adjustment,
                value=vp.yadjustment.value, range=vp.yadjustment.range, page=vp.yadjustment.page))
        if nd_nvl_phase == 'restored' and nd_driver != 'native':
            vnf_player.choice_delay_offset_scroll = .8
            vnf_player.choice_delay_offset_no_scroll = .8
        with open(nd_probe_root + '/nvl-evidence.json', 'w') as stream:
            nd_json.dump(nd_nvl_evidence, stream)
        nd_write()

    def nd_nvl_native_tick():
        global nd_nvl_click_phase, nd_nvl_settle_ticks, nd_nvl_input_attempt
        if nd_nvl_click_phase == 1:
            nd_nvl_settle_ticks += 1
            if nd_nvl_settle_ticks < 5:
                return
            focused = renpy.display.focus.get_focused()
            if getattr(getattr(focused, 'action', None), 'value', None) != 5:
                # A redraw can discard the queued motion. Clear only the SDK
                # test pointer so retrying this center posts fresh motion.
                nd_mouse.reset()
                nd_nvl_click_phase = 0
                return
            # Activate the natively focused choice through the SDK test key
            # API. A pointer down inside a draggable viewport can instead
            # begin a scroll grab; that is not this lifecycle oracle's input.
            action = focused.action
            if type(action) is not renpy.ui.ChoiceReturn or action.value != 5:
                raise RuntimeError('NVL native target is not the owned bare ChoiceReturn(5)')
            count = len(nd_current.setdefault('native_input_submissions', [])) + 1
            if count > 3:
                raise RuntimeError('NVL native Enter exhausted three witnessed submissions')
            token = '%s:%s:%s' % (id(nd_current), nd_current['case'], count)
            nd_nvl_input_attempt = dict(token=token, widget=focused, action=action,
                action_calls=0, native_action_calls=0, button_calls=0,
                button_none=0, dispatch_finished=False)
            nd_current['native_input_submissions'].append(token)
            nd_nvl_input_record('submitted')
            nd_control_key('RETURN', attempt=token)
            nd_nvl_click_phase = 2
            return
        if nd_nvl_click_phase == 2:
            # Tagged input is queued: another timer tick can precede its
            # dispatch. Keep the activation phase until the native button's
            # return is observed. The enclosing menu also releases Enter on
            # exit, when this timer no longer gets another callback.
            if nd_current.get('native_activations'):
                nd_control_key('RETURN', up=True)
                nd_nvl_click_phase = 3
                return
            attempt = nd_nvl_input_attempt
            if not (attempt is not None and attempt['dispatch_finished']
                    and attempt['button_calls'] == 1 and attempt['button_none'] == 1
                    and attempt['action_calls'] == 0
                    and attempt['native_action_calls'] == 0
                    and attempt['widget'].action is attempt['action']
                    and type(attempt['action']) is renpy.ui.ChoiceReturn and attempt['action'].value == 5):
                return
            # No elapsed-time retry: only this owned bare ChoiceReturn's fully
            # dispatched, unexecuted event permits a fresh native submission.
            nd_control_key('RETURN', up=True)
            nd_nvl_input_record('released_after_witnessed_nonexecution')
            if len(nd_current['native_input_submissions']) >= 3:
                raise RuntimeError('NVL native Enter exhausted three witnessed submissions')
            nd_nvl_input_record('reacquire_after_witnessed_nonexecution')
            nd_nvl_input_attempt = None
            nd_mouse.reset()
            nd_nvl_click_phase = 0
            return
        if nd_nvl_click_phase:
            return
        vp = nd_nvl_viewport()
        if vp is None:
            return
        if nd_nvl_phase == 'restored':
            for focus in renpy.display.focus.focus_list:
                action = getattr(focus.widget, 'action', None)
                if getattr(action, 'value', None) == 5 and focus.y is not None and focus.h >= 80 and focus.w >= 300:
                    nd_mouse.move_mouse(focus.x + focus.w/2, focus.y + focus.h/2)
                    nd_nvl_settle_ticks = 0
                    nd_nvl_click_phase = 1
                    return
        if nd_nvl_phase in ('initial', 'restored'):
            nd_mouse.move_mouse(400, 200)
            nd_mouse.press_mouse(4)
            nd_mouse.release_mouse(4)

screen nvl(items, dialogue=None):
    if nd_nvl_visible:
        if nd_current['case'] == 'nvl_transform_rebuild':
            frame at Transform(xoffset=0):
                background None
                padding (0, 0)
                use nd_nvl_view(items)
        else:
            use nd_nvl_view(items)
    timer .05 repeat True action nd_nvl_get_sample_action()

screen nd_nvl_view(items):
    viewport:
        xpos 100 ypos 100
        xsize nd_nvl_width ysize 300
        yinitial 1.0
        scrollbars 'vertical'
        mousewheel True
        draggable True
        vbox:
            spacing 10
            for item in items:
                textbutton item.caption:
                    action item.action
                    xsize 700 ysize 100
