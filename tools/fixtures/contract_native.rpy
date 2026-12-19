# Owned native contract controls; no product callbacks are replaced.
init -10001 python:
    import os as cn_os
    import json as cn_json
    import sys as cn_sys
    import types as cn_types
    import renpy as cn_engine
    cn_engine.safe_mode_checked = True
    config.save_directory = None
    cn_root = cn_os.environ['OWNED_DIFFERENTIAL_ROOT']
    with open(cn_root + '/contract-options.json') as cn_stream:
        cn_options = cn_json.load(cn_stream)
    cn_driver = cn_options['driver']
    # This oracle deliberately survives the native rollback it observes.
    cn_runtime = cn_types.ModuleType('owned_contract_oracle'.encode('ascii')
        if cn_sys.version_info[0] < 3 else 'owned_contract_oracle')
    cn_runtime.marks = cn_json.loads('[]')
    cn_runtime.used = set()
    cn_runtime.seen = set()
    cn_runtime.key_index = 0
    cn_runtime.input_enter = False
    cn_runtime.value = ''
    cn_runtime.synthetic_mask = None
    cn_runtime.progress_phase = 'initial'
    cn_runtime.last_line = None
    cn_runtime.progress_baseline = False
    cn_runtime.retry_phase = 'wrong'
    cn_runtime.retry_snapshot = None
    cn_case = None
    cn_terminal = False
    cn_secret = 'owned-human-late-mask-563'
    cn_text = 'owned-context-text'
    cn_sibling_text = 'owned-sibling-text'
    cn_mask_text = 'owned-synthetic-private-617'
    cn_disabled_text = 'owned-disabled-answer'
    cn_retry_wrong = 'owned-wrong-answer'
    cn_retry_correct = 'owned-correct-answer'
    def cn_mark(row):
        cn_runtime.marks.append(row)
        with open(cn_root + '/contract-marks.json', 'w') as stream:
            cn_json.dump(cn_runtime.marks, stream)
    def cn_marker(name):
        key = str(cn_case) + '-' + name
        if key in cn_runtime.used or not cn_os.path.exists(cn_root + '/' + key):
            return False
        cn_runtime.used.add(key)
        return True
    with open(cn_root + '/marks.json', 'w') as cn_stream:
        cn_json.dump({'cases': [{'case': 'contract_native', 'complete': False}]}, cn_stream)

init python:
    import renpy.test.testkey as cn_key
    import renpy.test.testmouse as cn_mouse
    import pygame as cn_pygame
    def cn_code(function):
        function = getattr(function, '__func__', getattr(function, 'im_func', function))
        return getattr(function, '__code__', getattr(function, 'func_code', None))
    cn_input_arguments = cn_code(cn_engine.exports.input).co_varnames[:cn_code(cn_engine.exports.input).co_argcount]
    cn_has_screen = 'screen' in cn_input_arguments
    cn_input_screen = 'cn_form' if cn_has_screen else 'input'
    def cn_in_rollback():
        # 6.99's renpy.in_rollback() lacks the after_rollback flag that 7.x
        # and 8.x add to it; the oracle asks the later question.
        return bool(cn_engine.game.log.in_rollback() or cn_engine.game.after_rollback)
    def cn_widget(screen, name):
        return getattr(renpy, 'get_displayable', renpy.get_widget)(screen, name)
    cn_input_code = cn_code(cn_engine.display.behavior.Input.event)
    cn_text_code = cn_code(cn_engine.text.text.Text.event)
    cn_say_code = cn_code(cn_engine.display.behavior.SayBehavior.event)
    cn_keymap_code = cn_code(cn_engine.display.behavior.Keymap.event)
    cn_retry_set_code = cn_code(ScreenVariableInputValue.set_text)
    cn_retry_enter_code = cn_code(InputValue.enter)
    cn_input_update_code = cn_code(cn_engine.display.behavior.Input.update_text)
    cn_input_sync_code = cn_code(cn_engine.display.behavior.input_post_per_interact)
    cn_progress_code = None

    def cn_profile(frame, event, result):
        if globals().get('cn_case') is None:
            return
        if event == 'return' and cn_progress_code is not None and frame.f_code is cn_progress_code:
            cn_mark(['progress_tick', cn_case, cn_terminal, cn_runtime.progress_phase])
            if cn_case == 'progress_rollback' and not cn_terminal:
                cn_runtime.progress_baseline = True
        if (event == 'return' and cn_case == 'input_cleared_retry'
                and (frame.f_code is cn_retry_set_code or frame.f_code is cn_retry_enter_code)):
            value = frame.f_locals.get('self')
            if frame.f_code is cn_retry_set_code:
                caller = frame.f_back
                native_sync = (caller is not None and caller.f_code is cn_input_update_code
                    and caller.f_back is not None and caller.f_back.f_code is cn_input_sync_code)
                cn_mark(['retry_native_sync' if native_sync else 'retry_set_text', cn_case, cn_runtime.retry_phase,
                    frame.f_locals.get('s'), id(value.screen),
                    renpy.current_screen() is value.screen])
            elif frame.f_code is cn_retry_enter_code:
                cn_mark(['retry_enter', cn_case, cn_runtime.retry_phase,
                    id(value.screen), value.get_text(), result])
        # Screen eval frames can use MultipleDict locals without dict.get.
        # Only the native event functions below are part of this observer.
        if (event != 'call' or not any(frame.f_code is code for code in
                (cn_input_code, cn_say_code, cn_text_code, cn_keymap_code))):
            return
        ev = frame.f_locals.get('ev')
        if not getattr(ev, 'test', False):
            return
        if frame.f_code is cn_input_code and getattr(ev, 'type', None) in (cn_pygame.KEYDOWN, cn_pygame.TEXTINPUT):
            cn_mark(['native_input_event', cn_case, ev.type, True])
        if frame.f_code is cn_say_code and getattr(ev, 'type', None) == cn_pygame.KEYDOWN:
            cn_mark(['native_say_event', cn_case, ev.key, True])
        if frame.f_code is cn_text_code and getattr(ev, 'type', None) == cn_pygame.MOUSEBUTTONUP:
            cn_mark(['native_text_click', cn_case, True])
        if frame.f_code is cn_keymap_code and getattr(ev, 'type', None) == cn_pygame.KEYDOWN and getattr(ev, 'key', None) == cn_pygame.K_F1:
            cn_mark(['native_alternate_event', cn_case, True])

    def cn_press(code):
        fields = dict(key=code, scancode=code, mod=0, repeat=False, unicode=None)
        cn_mouse.post(cn_pygame.KEYDOWN, **fields)
        fields.pop('unicode')
        cn_mouse.post(cn_pygame.KEYUP, **fields)

    def cn_field():
        try:
            if cn_case == 'input_sibling':
                return cn_widget('cn_sibling_form', 'username')
            if cn_case == 'synthetic_mask':
                return cn_widget('cn_mask_form', 'username')
            if cn_case in ('input_disabled', 'input_disabled_animated'):
                return cn_widget('cn_disabled_form', 'username')
            if cn_case == 'input_cleared_retry':
                return cn_widget('cn_retry_form', 'answer')
            return cn_widget(cn_input_screen, 'input')
        except Exception:
            return None

    class CNValue(InputValue):
        default = True
        def get_text(self):
            return cn_runtime.value
        def set_text(self, value):
            cn_runtime.value = value
        def enter(self):
            owner = renpy.get_screen(cn_input_screen)
            current = renpy.current_screen()
            SetScreenVariable('submitted', True)()
            cn_mark(['enter_scope', cn_case, current is owner,
                bool(owner.scope.get('submitted')), self.get_text()])
            return None

    def cn_input_properties():
        # Keep these properties in a screen default. SDK 6 re-evaluates
        # inline properties on redraw, which would replace the custom writer
        # between publication and typing. This case tests Enter's scope.
        return dict(value=CNValue()) if cn_case == 'input_context' else {}

    class CNDisabledValue(InputValue):
        default = True
        def get_text(self):
            return cn_runtime.value
        def set_text(self, value):
            cn_runtime.value = value
            owner = renpy.get_screen('cn_disabled_form')
            widget = cn_widget('cn_disabled_form', 'username')
            if value == cn_disabled_text:
                widget.editable = False
                renpy.set_editable_input_value(self, False)
            cn_mark(['disabled_field_changed', cn_case, value,
                     renpy.current_screen() is owner, widget.editable])
            renpy.restart_interaction()
        def enter(self):
            widget = cn_widget('cn_disabled_form', 'username')
            cn_mark(['disabled_submit', cn_case, widget.editable, self.get_text()])
            return 'owned-disabled-submitted'

    def cn_username_changed(value):
        owner = renpy.get_screen('cn_sibling_form')
        sibling = cn_widget('cn_sibling_form', 'input')
        cn_runtime.value = value
        cn_mark(['username_changed', cn_case, value, renpy.current_screen() is owner,
                 sibling.content, sibling.mask, sibling.editable])
        renpy.restart_interaction()

    def cn_mask_changed(value):
        owner = renpy.get_screen('cn_mask_form')
        widget = cn_widget('cn_mask_form', 'username')
        cn_runtime.value = value
        cn_mark(['masked_field_changed', cn_case, value,
                 renpy.current_screen() is owner, widget.mask])
        renpy.restart_interaction()

    def cn_retry_validation(stage):
        owner = renpy.get_screen('cn_retry_form')
        widget = cn_field()
        cn_mark(['retry_validation', cn_case, stage, id(owner),
                 owner.scope.get('answer'), widget.content,
                 renpy.current_screen() is owner])
        if stage == 'after':
            cn_runtime.retry_phase = 'correct'

    def cn_tick():
        if cn_case is None:
            return
        if cn_case.startswith('advance_'):
            try:
                widget = cn_widget('cn_say', 'what')
            except Exception:
                widget = None
            if widget is None:
                return
            key = cn_case + '-shown'
            if key not in cn_runtime.seen:
                cn_runtime.seen.add(key)
                cn_mark(['shown', cn_case])
            if cn_marker('ordinary-key'):
                cn_press(cn_pygame.K_RETURN)
                cn_mark(['ordinary_key_sent', cn_case])
            if cn_marker('alternate'):
                cn_press(cn_pygame.K_F1)
                cn_mark(['alternate_key_sent', cn_case])
            return
        if cn_case == 'progress_rollback':
            try:
                widget = cn_widget('cn_progress_say', 'what')
                raw = widget.text_parameter
                text = raw if isinstance(raw, (str, type(u''))) else ''.join(raw)
            except Exception:
                return
            key = (text, cn_runtime.progress_phase)
            if key != cn_runtime.last_line:
                cn_runtime.last_line = key
                cn_mark(['progress_line', cn_case, text, cn_terminal,
                         cn_runtime.progress_phase, cn_in_rollback(),
                         getattr(globals().get('_vnf_runtime'), 'timeline_serial', None)])
            if cn_marker('second'):
                cn_press(cn_pygame.K_RETURN)
            if cn_marker('rollback'):
                cn_runtime.progress_phase = 'rolled'
                cn_mark(['rollback_requested', cn_case, cn_terminal,
                    renpy.can_rollback(),
                    cn_engine.game.log.rollback_limit,
                    [[bool(item.checkpoint), bool(item.hard_checkpoint)] for item in cn_engine.game.log.log[-8:]]])
                renpy.rollback(force=True, checkpoints=1)
            if cn_marker('finish'):
                cn_press(cn_pygame.K_F2)
            return
        widget = cn_field()
        if widget is None:
            return
        key = cn_case + '-field'
        if key not in cn_runtime.seen:
            cn_runtime.seen.add(key)
            cn_mark(['field', cn_case, type(widget).__name__, getattr(widget, 'mask', None)])
        if cn_case == 'input_cleared_retry':
            owner = renpy.get_screen('cn_retry_form')
            snapshot = (id(owner), owner.scope.get('answer'), widget.content, widget.editable)
            if snapshot != cn_runtime.retry_snapshot:
                cn_runtime.retry_snapshot = snapshot
                cn_mark(['retry_field', cn_case, cn_runtime.retry_phase] + list(snapshot))
            if cn_marker('validate'):
                cn_press(cn_pygame.K_F3)
            for stage in ('first', 'correct'):
                if cn_marker('checkpoint-' + stage):
                    cn_mark(['retry_checkpoint', cn_case, stage] + list(snapshot))
        if cn_case == 'human_mask' and cn_marker('mask'):
            # A game can change its live native Text/Input mask after showing it.
            # No text/content assignment and no replacement interaction.
            widget.mask = '*'
            renpy.redraw(widget, 0)
            cn_mark(['mask_changed', cn_case, widget.mask])
        if cn_case == 'synthetic_mask':
            if cn_marker('mask'):
                cn_runtime.synthetic_mask = '*'
                renpy.restart_interaction()
            key = cn_case + '-mask-redrawn'
            if widget.mask == '*' and key not in cn_runtime.seen:
                cn_runtime.seen.add(key)
                cn_mark(['mask_redrawn', cn_case, widget.mask, widget.content])
        if cn_marker('begin-keys') or (cn_case == 'input_cleared_retry' and cn_marker('correct-keys')):
            cn_runtime.key_index = 0
            cn_runtime.input_enter = False
            cn_runtime.used.add(cn_case + '-typing')
        if cn_case + '-typing' in cn_runtime.used and not cn_runtime.input_enter:
            value = (cn_secret if cn_case == 'human_mask' else
                     cn_sibling_text if cn_case == 'input_sibling' else
                     cn_disabled_text if cn_case in ('input_disabled', 'input_disabled_animated') else
                     (cn_retry_wrong if cn_runtime.retry_phase == 'wrong' else cn_retry_correct) if cn_case == 'input_cleared_retry' else
                     cn_mask_text if cn_case == 'synthetic_mask' else cn_text)
            if cn_runtime.key_index < len(value):
                char = value[cn_runtime.key_index]
                cn_key.down(None, char)
                cn_key.up(None, char)
                cn_runtime.key_index += 1
            else:
                cn_runtime.input_enter = True
                cn_press(cn_pygame.K_RETURN)
                cn_mark(['input_enter_sent', cn_case, getattr(widget, 'mask', None)])
        if cn_marker('finish'):
            cn_press(cn_pygame.K_F1)
        if cn_marker('abort'):
            cn_press(cn_pygame.K_F2)

    config.periodic_callbacks.append(cn_tick)
    def cn_interact():
        if cn_case == 'progress_rollback' and cn_runtime.progress_phase == 'rolled':
            cn_mark(['rollback_interaction', cn_case,
                     bool(cn_engine.game.after_rollback), cn_in_rollback(), cn_terminal])
    config.interact_callbacks.append(cn_interact)
    cn_blocker = Character(None, screen='cn_say', advance=False, what_slow_cps=0)
    cn_story = Character(None, screen='cn_progress_say', what_slow_cps=0)
    with open(cn_root + '/contract-capabilities.json', 'w') as cn_stream:
        cn_json.dump(dict(version=cn_engine.version_only, input_value_enter=True,
            screen_context_pop_restores='_current_screen' not in cn_code(
                cn_engine.display.screen.pop_current_screen).co_varnames), cn_stream)

init 1000 python:
    if cn_driver != 'native':
        _vnf_add_progress_node('owned_contract_ending', check=lambda: cn_terminal,
            terminal=True, game_terminal=True, label_trigger=False)
        cn_progress_code = cn_code(_vnf_periodic_progress_check)

screen cn_say(who, what):
    text what id 'what' align (0.5, 0.5)
    key 'K_F1' action Jump('cn_alternate')

screen cn_progress_say(who, what):
    text what id 'what' align (0.5, 0.5)
    key 'K_F2' action Jump('cn_progress_done')

screen cn_form(prompt):
    default submitted = False
    default cn_properties = cn_input_properties()
    vbox:
        align (0.5, 0.5)
        text prompt
        input id 'input' properties cn_properties
        if submitted:
            textbutton 'Finish Context' action Return('owned-context-finished')
    if submitted:
        key 'K_F1' action Return('owned-context-finished')
    key 'K_F2' action Return('owned-context-aborted')

screen cn_sibling_form():
    modal True
    vbox:
        align (0.5, 0.5)
        text 'Owned sibling form'
        input id 'username' default cn_runtime.value changed cn_username_changed
        input id 'input' default '' properties {'editable': False, 'mask': '*'}
        if cn_runtime.value == cn_sibling_text:
            textbutton 'Finish Sibling' action Return('owned-sibling-finished')
    if cn_runtime.value == cn_sibling_text:
        key 'K_F1' action Return('owned-sibling-finished')
    key 'K_F2' action Return('owned-sibling-aborted')

screen cn_mask_form():
    modal True
    vbox:
        align (0.5, 0.5)
        text 'Owned synthetic mask form'
        input id 'username' default cn_runtime.value changed cn_mask_changed properties {'mask': cn_runtime.synthetic_mask}
        if cn_runtime.value == cn_mask_text:
            textbutton 'Finish Mask' action Return('owned-mask-finished')
    if cn_runtime.value == cn_mask_text:
        key 'K_F1' action Return('owned-mask-finished')
    key 'K_F2' action Return('owned-mask-aborted')

screen cn_disabled_form():
    modal True
    default owned_value = CNDisabledValue()
    vbox:
        align (0.5, 0.5)
        text 'Owned disabled field form'
        input id 'username' value owned_value
        if cn_runtime.value == cn_disabled_text:
            textbutton 'Finish Disabled' action Return('owned-disabled-finished')
    if cn_runtime.value == cn_disabled_text:
        key 'K_F1' action Return('owned-disabled-finished')
    key 'K_F2' action Return('owned-disabled-aborted')

screen cn_retry_form():
    modal True
    default answer = ''
    vbox:
        align (0.5, 0.5)
        text 'Owned retry form'
        input id 'answer' value ScreenVariableInputValue('answer', returnable=False)
        if answer == cn_retry_wrong:
            textbutton 'Validate Retry' action [Function(cn_retry_validation, 'before'), SetScreenVariable('answer', ''), Function(cn_retry_validation, 'after')]
        if answer == cn_retry_correct:
            textbutton 'Finish Retry' action Return('owned-retry-finished')
    if answer == cn_retry_wrong:
        key 'K_F3' action [Function(cn_retry_validation, 'before'), SetScreenVariable('answer', ''), Function(cn_retry_validation, 'after')]
    if answer == cn_retry_correct:
        key 'K_F1' action Return('owned-retry-finished')
    key 'K_F2' action Return('owned-retry-aborted')

init 10:
    screen input(prompt):
        # SDK6's fixed-name input must own this screen variable directly.
        # `use cn_form` would put its default in a different SL2 scope.
        default submitted = False
        default cn_properties = cn_input_properties()
        vbox:
            align (0.5, 0.5)
            text prompt
            input id 'input' properties cn_properties
            if submitted:
                textbutton 'Finish Context' action Return('owned-context-finished')
        if submitted:
            key 'K_F1' action Return('owned-context-finished')
        key 'K_F2' action Return('owned-context-aborted')

label main_menu:
    if cn_driver == 'native':
        $ Start()()
    $ ui.interact()
    jump main_menu

label start:
    $ cn_sys.setprofile(cn_profile)
    $ cn_index = 0
    jump cn_next

label cn_next:
    if cn_index >= len(cn_options['cases']):
        $ cn_mark(['complete', cn_engine.version_only])
        while True:
            $ renpy.pause(1, hard=True)
    $ cn_case = cn_options['cases'][cn_index]
    $ cn_index += 1
    $ cn_mark(['ready', cn_case])
    # A check node's first gameplay sample (a story line or the 5 s periodic
    # check) is its baseline, not an edge. In its own project progress_rollback
    # has no earlier line, so it also waits for one scheduled sample of the
    # unreached node, as a real playthrough is observed before its ending flag
    # is set. The wait stays in this loop: on 6.99 a pause between it and the
    # flag becomes the rollback's replayed interaction.
    while not cn_os.path.exists(cn_root + '/' + cn_case + '-begin') or (cn_case == 'progress_rollback'
            and cn_progress_code is not None and not cn_runtime.progress_baseline):
        $ renpy.pause(0.1, hard=True)
    if cn_case.startswith('advance_'):
        jump cn_advance
    if cn_case == 'progress_rollback':
        jump cn_progress
    if cn_case == 'input_sibling':
        $ cn_runtime.value = ''
        call screen cn_sibling_form
        $ cn_mark(['returned', cn_case, _return])
        jump cn_next
    if cn_case == 'synthetic_mask':
        $ cn_runtime.value = ''
        $ cn_runtime.synthetic_mask = None
        call screen cn_mask_form
        $ cn_mark(['returned', cn_case, _return])
        jump cn_next
    if cn_case in ('input_disabled', 'input_disabled_animated'):
        $ cn_runtime.value = ''
        call screen cn_disabled_form
        $ cn_mark(['returned', cn_case, _return])
        jump cn_next
    if cn_case == 'input_cleared_retry':
        $ cn_runtime.retry_phase = 'wrong'
        $ cn_runtime.retry_snapshot = None
        call screen cn_retry_form
        $ cn_mark(['returned', cn_case, _return])
        jump cn_next
    $ cn_runtime.value = ''
    $ cn_return = renpy.input('Owned ' + cn_case, **({'screen': 'cn_form'} if cn_has_screen else {}))
    $ cn_mark(['returned', cn_case, cn_return])
    jump cn_next

label cn_advance:
    $ cn_blocker('Owned alternate continue: F1')
    $ cn_mark(['bypassed', cn_case])
    jump cn_next

label cn_alternate:
    $ cn_mark(['alternate', cn_case])
    jump cn_next

label cn_progress:
    $ cn_terminal = True
    cn_story 'Owned ending checkpoint one'
    cn_story 'Owned ending checkpoint two'
    $ cn_mark(['unexpected_progress_advance', cn_case])
    jump cn_next

label cn_progress_done:
    $ cn_mark(['progress_finished', cn_case, cn_terminal])
    jump cn_next
