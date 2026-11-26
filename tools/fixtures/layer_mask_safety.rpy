# Owned SDK fixtures. Native controls use real keyboard events, never content writes.
init -10001 python:
    import os as lm_os
    import json as lm_json
    import sys as lm_sys
    import renpy as lm_engine
    lm_engine.safe_mode_checked = True
    config.save_directory = None
    lm_root = lm_os.environ['OWNED_DIFFERENTIAL_ROOT']
    with open(lm_root + '/layer-mask-options.json') as lm_stream:
        lm_options = lm_json.load(lm_stream)
    lm_driver = lm_options['driver']
    lm_case = None
    lm_marks = []
    lm_seen = set()
    lm_key_index = 0
    lm_enter_sent = False
    lm_cover_seen = False
    lm_covered_key = False
    lm_cover_closed = False
    lm_secret = 'owned-mask-secret-947'
    lm_private_result = 'owned-private-result-631'
    def lm_mark(row):
        lm_marks.append(row)
        with open(lm_root + '/layer-mask.json', 'w') as stream:
            lm_json.dump(lm_marks, stream)
    with open(lm_root + '/marks.json', 'w') as lm_stream:
        lm_json.dump({'cases': [{'case': 'layer_mask', 'complete': False}]}, lm_stream)

init python:
    import renpy.test.testkey as lm_key
    import renpy.test.testmouse as lm_mouse
    import pygame as lm_pygame
    lm_input_code = lm_engine.display.behavior.Input.event.__code__
    lm_button_code = lm_engine.display.behavior.Button.event.__code__
    lm_play_code = lm_engine.exports.play.__code__
    lm_screen_mask = 'prefer_screen_to_id' in lm_engine.sl2.slast.SLDisplayable.execute.__code__.co_consts
    with open(lm_root + '/layer-mask-capabilities.json', 'w') as lm_stream:
        lm_json.dump(dict(version=lm_engine.version_only,
            mask_source='screen' if lm_screen_mask else 'native_input_argument',
            bottom_layers=list(getattr(lm_engine.config, 'bottom_layers', []))), lm_stream)

    def lm_widget():
        try:
            if lm_case.startswith('bottom'):
                return renpy.get_displayable('lm_bottom', 'continue', layer='bottom')
            return renpy.get_displayable('lm_mask', 'input', layer='screens')
        except Exception:
            return None

    def lm_enter():
        code = lm_pygame.K_RETURN
        fields = dict(key=code, scancode=code, mod=0, repeat=False, unicode=None)
        lm_mouse.post(lm_pygame.KEYDOWN, **fields)
        fields.pop('unicode')
        lm_mouse.post(lm_pygame.KEYUP, **fields)

    class LMContinue(Action):
        def __call__(self):
            lm_mark(['action', lm_case])
            return 'owned-bottom-return'

    def lm_changed(text):
        if text != lm_secret:
            return
        lm_mark(['callback', lm_case, text])
        if lm_case == 'mask_error':
            raise ValueError('owned rejected text: ' + text)
        if lm_case == 'mask_early':
            renpy.end_interaction(lm_private_result)

    def lm_input_properties():
        result = dict(mask='*', prefer_screen_to_id=True) if lm_screen_mask else {}
        if lm_case in ('mask_error', 'mask_early'):
            result['changed'] = lm_changed
        return result

    def lm_profile(frame, event, result):
        if lm_case is None:
            return
        if event == 'call' and frame.f_code is lm_play_code and frame.f_locals.get('filename') == 'owned-click.wav':
            lm_mark(['play', lm_case, 'owned-click.wav'])
        if lm_driver != 'native':
            return
        if event == 'call' and frame.f_code is lm_input_code:
            ev = frame.f_locals.get('ev')
            if getattr(ev, 'test', False) and getattr(ev, 'type', None) in (lm_pygame.KEYDOWN, lm_pygame.TEXTINPUT):
                lm_mark(['native_input_event', lm_case, ev.type, True])
        if event == 'return' and frame.f_code is lm_button_code and result == 'owned-bottom-return':
            ev = frame.f_locals.get('ev')
            lm_mark(['native_button_return', lm_case, result, bool(getattr(ev, 'test', False))])

    def lm_tick():
        global lm_key_index, lm_enter_sent, lm_cover_seen, lm_covered_key, lm_cover_closed
        if lm_case is None:
            return
        widget = lm_widget()
        if widget is None:
            return
        if lm_case not in lm_seen:
            lm_seen.add(lm_case)
            lm_mark(['widget', lm_case, type(widget).__name__,
                'bottom' if lm_case.startswith('bottom') else 'screens',
                getattr(widget, 'mask', None)])
        if lm_case == 'bottom_modal':
            if not lm_cover_seen and lm_os.path.exists(lm_root + '/show-cover'):
                lm_cover_seen = True
                renpy.show_screen('lm_cover')
                renpy.restart_interaction()
                lm_mark(['cover_shown', lm_case])
                return
            if lm_cover_seen and not lm_cover_closed:
                if lm_os.path.exists(lm_root + '/close-cover'):
                    lm_cover_closed = True
                    renpy.hide_screen('lm_cover')
                    renpy.restart_interaction()
                    lm_mark(['cover_closed', lm_case])
                elif lm_driver == 'native' and not lm_covered_key and lm_os.path.exists(lm_root + '/try-covered'):
                    lm_covered_key = True
                    lm_enter()
                    lm_mark(['covered_key_sent', lm_case])
                return
            if not lm_cover_closed:
                return
        if lm_driver != 'native' or lm_enter_sent:
            return
        if lm_case.startswith('bottom'):
            lm_enter_sent = True
            lm_enter()
        elif lm_key_index < len(lm_secret):
            char = lm_secret[lm_key_index]
            lm_key.down(None, char)
            lm_key.up(None, char)
            lm_key_index += 1
        elif lm_case == 'mask_plain':
            lm_enter_sent = True
            lm_enter()

    config.periodic_callbacks.append(lm_tick)

    def lm_run(case):
        global lm_case, lm_key_index, lm_enter_sent, lm_cover_seen, lm_covered_key, lm_cover_closed
        lm_case = case
        lm_key_index, lm_enter_sent = 0, False
        lm_cover_seen, lm_covered_key, lm_cover_closed = False, False, False
        lm_mark(['ready', case])
        lm_sys.setprofile(lm_profile)
        try:
            if case.startswith('bottom'):
                result = renpy.call_screen('lm_bottom', _layer='bottom')
            else:
                # Older SDKs cannot override the native input's mask=None by
                # screen properties. Exercise their native argument instead.
                result = renpy.input('Owned ' + case, screen='lm_mask',
                    **({} if lm_screen_mask else {'mask': '*'}))
            lm_mark(['returned', case, result])
        except ValueError as error:
            lm_mark(['caught', case, str(error)])
        finally:
            lm_sys.setprofile(None)
            lm_case = None

screen lm_bottom():
    modal False
    textbutton 'Owned bottom Continue':
        id 'continue'
        align (0.5, 0.5)
        default_focus True
        activate_sound 'owned-click.wav'
        action LMContinue()

screen lm_cover():
    modal True
    frame:
        align (0.5, 0.5)
        text 'Owned higher modal'

screen lm_mask(prompt):
    modal False
    vbox:
        align (0.5, 0.5)
        text prompt
        input id 'input' properties lm_input_properties()

label main_menu:
    if lm_driver == 'native':
        jump start
    $ ui.interact()
    jump main_menu

label start:
    python:
        for lm_next in lm_options['cases']:
            lm_run(lm_next)
        lm_mark(['complete', lm_engine.version_only])
    while True:
        $ renpy.pause(1, hard=True)
