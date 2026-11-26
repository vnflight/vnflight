# Owned fixture: no game-specific screens, assets, labels or callbacks.
# Native delivery of advance, Button subclasses, Drag clicks and a game's own
# display_menu. Advance keeps auto-forward and skipping on, a mouse-only,
# modifier-only or pad-only dismiss still meets the game's bindings, a click the
# control declines is refused, and a press acted on before a declined release is
# reported as possibly applied.
init -10001 python:
    import os as nv_os
    import json as nv_json
    import renpy as nv_engine
    nv_engine.safe_mode_checked = True
    config.save_directory = None
    nv_root = nv_os.environ['OWNED_DIFFERENTIAL_ROOT']
    nv_marks = []
    def nv_mark(row):
        nv_marks.append(row)
        with open(nv_root + '/delivery.json', 'w') as f:
            nv_json.dump(nv_marks, f)
    with open(nv_root + '/marks.json', 'w') as f:
        nv_json.dump({'cases': [{'case': 'native_delivery', 'complete': False}]}, f)

init python:
    nv_armed = False

    class NvConfirmButton(renpy.display.behavior.Button):
        """Sells only on a second click: the first click arms it."""
        def event(self, ev, x, y, st):
            if (renpy.display.behavior.map_event(ev, 'button_select') and self.is_focused()
                    and not store.nv_armed):
                store.nv_armed = True
                nv_mark(['confirm', 'armed'])
                renpy.restart_interaction()
                raise renpy.display.core.IgnoreEvent()
            return super(NvConfirmButton, self).event(ev, x, y, st)

    nv_confirm_button = NvConfirmButton(Text('Sell owned item'), action=Return('sold'))

    class NvDeclineButton(renpy.display.behavior.Button):
        """Its own event() declines every click (a locked control)."""
        def event(self, ev, x, y, st):
            if renpy.display.behavior.map_event(ev, 'mousedown_1'):
                return None
            if renpy.display.behavior.map_event(ev, 'button_select'):
                nv_mark(['decline', 'seen'])
                return None
            return super(NvDeclineButton, self).event(ev, x, y, st)

    nv_decline_button = NvDeclineButton(Text('Locked owned item'), action=Return('locked'))

    class NvPressButton(renpy.display.behavior.Button):
        """Acts on the press and declines the release."""
        def event(self, ev, x, y, st):
            if renpy.display.behavior.map_event(ev, 'mousedown_1') and self.is_focused():
                nv_mark(['press', 'acted'])
                raise renpy.display.core.IgnoreEvent()
            if renpy.display.behavior.map_event(ev, 'button_select'):
                return None
            return super(NvPressButton, self).event(ev, x, y, st)

    nv_press_button = NvPressButton(Text('Press owned lever'), action=Return('lever'))

    def nv_auto_forward(on):
        # Auto-forward as the preferences screen's toggle leaves it, with the
        # SDK default "stop after click"; slow enough never to fire itself.
        _preferences.using_afm_enable = on
        _preferences.afm_after_click = False
        _preferences.afm_time = 1000 if on else 15
        _preferences.afm_enable = on

    nv_keyboard_dismiss = config.keymap['dismiss']
    def nv_only_dismiss(binding):
        config.keymap['dismiss'] = [binding] if binding else nv_keyboard_dismiss
        renpy.clear_keymap_cache()

    def nv_token_clicked(*args):
        nv_mark(['drag', 'clicked'])
        return 'token'

    # A game's own renderer, replaced during its ordinary init.
    nv_previous_display_menu = renpy.display_menu
    def nv_display_menu(items, *args, **kwargs):
        nv_mark(['custom display_menu', len(items)])
        return nv_previous_display_menu(items, *args, **kwargs)
    renpy.display_menu = nv_display_menu

screen nv_wait():
    key 'dismiss' action NullAction()
    textbutton 'Release owned wait' action Hide('nv_wait') align (0.5, 0.3)

screen nv_mouse_wait():
    key 'dismiss' action NullAction()
    textbutton 'Release owned guard' action Hide('nv_mouse_wait') align (0.5, 0.3)

screen nv_reroute():
    key 'dismiss' action Jump('nv_caught')

screen nv_confirm():
    add nv_confirm_button align (0.5, 0.5)

screen nv_decline():
    add nv_decline_button align (0.5, 0.4)
    add nv_press_button align (0.5, 0.55)
    textbutton 'Leave owned shop' action Return('left') align (0.5, 0.7)

screen nv_drag():
    drag:
        drag_name 'owned_token'
        draggable False
        droppable False
        clicked nv_token_clicked
        xpos 200
        ypos 200
        text 'Owned token'

label main_menu:
    $ ui.interact()
    jump main_menu

label start:
    $ nv_mark(['ready'])
    "Owned plain line."
    $ nv_auto_forward(True)
    "Owned auto-forward line."
    $ nv_mark(['afm', bool(_preferences.afm_enable), bool(_preferences.afm_after_click)])
    $ nv_auto_forward(False)
    $ _skipping = False
    $ config.skipping = 'slow'
    "Owned skipping line."
    $ nv_mark(['skipping', config.skipping])
    $ config.skipping = None
    $ _skipping = True
    $ nv_only_dismiss('mouseup_1')
    show screen nv_mouse_wait
    "Owned mouse-only wait line."
    $ nv_mark(['guard', 'mouseup_1'])
    $ nv_only_dismiss('shift_K_RETURN')
    show screen nv_mouse_wait
    "Owned modifier-only wait line."
    $ nv_mark(['guard', 'shift_K_RETURN'])
    $ nv_only_dismiss('pad_a_press')
    show screen nv_mouse_wait
    "Owned pad-only wait line."
    $ nv_mark(['guard', 'pad_a_press'])
    $ nv_only_dismiss(None)
    show screen nv_wait
    "Owned enforced wait line."
    $ nv_mark(['wait', 'passed'])
    show screen nv_reroute
    "Owned reroute line."
    hide screen nv_reroute
    $ nv_mark(['reroute', 'missed'])
    jump nv_after

label nv_caught:
    hide screen nv_reroute
    $ nv_mark(['reroute', 'caught'])

label nv_after:
    call screen nv_confirm
    $ nv_mark(['confirm', _return])
    call screen nv_decline
    $ nv_mark(['decline', _return])
    call screen nv_drag
    $ nv_mark(['drag', _return])
    $ nv_choice = renpy.display_menu([('Owned left', 'left'), ('Owned right', 'right')])
    $ nv_mark(['menu', nv_choice])
    $ nv_mark(['complete'])
    "Owned end."
    return
