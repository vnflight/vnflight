# Owned native Enter oracle. The runner never writes an Input's content.
init -10001 python:
    import os as ni_os
    import json as ni_json
    import sys as ni_sys
    import renpy as ni_engine
    ni_engine.safe_mode_checked = True
    config.save_directory = None
    ni_root = ni_os.environ['OWNED_DIFFERENTIAL_ROOT']
    with open(ni_root + '/input-options.json') as ni_stream:
        ni_options = ni_json.load(ni_stream)
    ni_driver = ni_options['driver']
    ni_marks = []
    ni_case = None
    ni_parent = None
    ni_value = None
    ni_submit = None
    ni_values = {}
    ni_seen = set()
    ni_key_index = 0
    ni_enter_sent = False
    ni_child_active = False
    ni_child_done = False
    ni_child_parent_field = None
    ni_background_changes = []
    ni_text = 'abc123'
    # The engine clears overlay_layers on any interaction restart. Use an
    # owned persistent layer to isolate same-name field binding from that
    # separate native lifecycle rule.
    ni_input_layer = 'ni_input_layer'

    def ni_mark(row):
        ni_marks.append(row)
        # The observer retries incomplete snapshots. In-place writes avoid a
        # Windows delete-sharing race with a concurrent read of the old file.
        with open(ni_root + '/input-submission.json', 'w') as stream:
            ni_json.dump(ni_marks, stream)

    with open(ni_root + '/marks.json', 'w') as ni_stream:
        ni_json.dump({'cases': [{'case': 'input_submission', 'complete': False}]}, ni_stream)

init python:
    renpy.add_layer(ni_input_layer, above='screens')
    import renpy.test.testkey as ni_key
    import renpy.test.testmouse as ni_mouse
    import pygame as ni_pygame

    def ni_field(layer=None):
        if layer is None:
            layer = ni_input_layer if ni_case == 'layered' else 'screens'
        try:
            lookup = getattr(renpy, 'get_displayable', renpy.get_widget)
            return lookup('ni_form' if ni_has_screen else 'input', 'input', layer=layer)
        except Exception:
            # The screen has not been assembled yet; no field is guessed.
            return None

    def ni_background_changed(value):
        ni_background_changes.append(value)
        ni_mark(['background_changed', ni_case, value])

    def ni_changed(value):
        ni_mark(['changed', ni_case, value])

    class NIValue(globals().get('InputValue', object)):
        default = True
        def __init__(self, case):
            self.case = case
        def get_text(self):
            return ni_values.get(self.case, '')
        def set_text(self, text):
            ni_values[self.case] = text
            ni_mark(['value_changed', self.case, text])
        def enter(self):
            ni_mark(['submit', self.case, self.get_text(), 'value'])
            if self.case == 'value_transform':
                return 'validated-result'
            return None

    class NISubmit(Action):
        def __init__(self, case):
            self.case = case
        def __call__(self):
            widget = ni_field()
            ni_mark(['submit', self.case, widget.content, 'action'])
            if self.case == 'action_transform':
                return 'validated-result'
            return None

    def ni_properties(background):
        if background:
            return dict(length=2, allow='0123456789', changed=ni_background_changed)
        if ni_case.startswith('value_'):
            return dict(value=ni_value)
        if ni_case.startswith('action_'):
            return dict(action=ni_submit)
        if ni_case == 'changed_only':
            return dict(changed=ni_changed)
        return {}

    def ni_control_enter(up=False):
        code = ni_pygame.K_RETURN
        fields = dict(key=code, scancode=code, mod=0, repeat=False)
        if not up:
            fields['unicode'] = None
        ni_mouse.post(ni_pygame.KEYUP if up else ni_pygame.KEYDOWN, **fields)

    def ni_code(method):
        function = getattr(method, '__func__', getattr(method, 'im_func', method))
        return getattr(function, '__code__', getattr(function, 'func_code', None))

    ni_event_code = ni_code(ni_engine.display.behavior.Input.event)
    ni_constructor_code = ni_code(ni_engine.display.behavior.Input.__init__)
    ni_arguments = ni_constructor_code.co_varnames[:ni_constructor_code.co_argcount]
    ni_has_action = 'action' in ni_arguments
    ni_has_value = 'value' in ni_arguments and 'InputValue' in globals()
    ni_text_code = ni_code(ni_engine.text.text.Text.__init__)
    ni_has_mask = 'mask' in ni_text_code.co_varnames[:ni_text_code.co_argcount]
    ni_has_screen = 'screen' in ni_code(ni_engine.exports.input).co_varnames[:ni_code(ni_engine.exports.input).co_argcount]
    ni_has_clear_keyword = '_clear_layers' in ni_code(ni_engine.game.invoke_in_new_context).co_consts
    # The SDK6 shim delivers through the legacy native event immediately;
    # SDK7/8 use the observation animation. This is a product delivery policy,
    # not an absent native input API or an exclusion of the context contract.
    ni_input_delivery = 'legacy_event' if ni_engine.version_only.startswith('6.') else 'animated_observation'
    ni_exclusions = dict((case, 'native_Input_action_parameter_unavailable')
        for case in ni_options['cases'] if case.startswith('action_') and not ni_has_action)
    ni_exclusions.update((case, 'native_Input_value_parameter_unavailable')
        for case in ni_options['cases'] if case.startswith('value_') and not ni_has_value)
    if 'layered' in ni_options['cases'] and not ni_has_screen:
        ni_exclusions['layered'] = 'native_input_screen_parameter_unavailable'
    ni_selected_cases = [case for case in ni_options['cases'] if case not in ni_exclusions]
    with open(ni_root + '/input-capabilities.json', 'w') as ni_stream:
        ni_json.dump(dict(version=ni_engine.version_only, input_action=ni_has_action,
            input_value=ni_has_value, input_mask=ni_has_mask, input_screen=ni_has_screen,
            screen_variable_input_value='ScreenVariableInputValue' in globals(),
            bottom_layers=hasattr(ni_engine.config, 'bottom_layers'),
            input_delivery=ni_input_delivery,
            child_preserve_layers='keyword' if ni_has_clear_keyword else 'config.context_clear_layers',
            input_layer=ni_input_layer, overlay_layers=list(config.overlay_layers),
            selected_cases=ni_selected_cases, exclusions=ni_exclusions), ni_stream)
    def ni_profile(frame, event, result):
        if ni_driver != 'native' or ni_case is None or event != 'return' or frame.f_code is not ni_event_code:
            return
        ev = frame.f_locals.get('ev')
        if getattr(ev, 'type', None) == ni_pygame.KEYDOWN and getattr(ev, 'key', None) == ni_pygame.K_RETURN:
            widget = frame.f_locals.get('self')
            ni_mark(['native_enter', ni_case, getattr(widget, 'content', None), result,
                     ni_engine.game.context() is ni_parent, bool(getattr(ev, 'test', False))])

    def ni_child():
        ni_mark(['child_entered', ni_case, ni_engine.game.context() is ni_parent,
                 ni_field() is not None])
        return renpy.ui.interact(type='owned-input-child', clear=False)

    def ni_tick():
        global ni_key_index, ni_enter_sent, ni_child_active, ni_child_done, ni_child_parent_field
        if ni_case is None:
            return
        parent = ni_engine.game.context() is ni_parent
        if ni_child_active and not parent:
            child_field = ni_field()
            ni_mark(['child_field', ni_case, child_field.content if child_field is not None else None,
                ni_child_parent_field.content, parent, child_field is ni_child_parent_field])
            if ni_os.path.exists(ni_root + '/release-child'):
                ni_mark(['child_release_requested', ni_case])
                renpy.end_interaction('owned-child-release')
            return
        if not parent:
            return
        field = ni_field()
        if field is None:
            return
        content = field.content
        signature = (ni_case, content)
        if signature not in ni_seen:
            ni_seen.add(signature)
            ni_mark(['field', ni_case, content])
            if content == '':
                ni_mark(['field_owner', ni_case, ni_engine.game.context() is ni_parent,
                         ni_input_layer if ni_case == 'layered' else 'screens',
                         type(field) is ni_engine.display.behavior.Input,
                         bool(field.editable)])
        if ni_case == 'nested' and not ni_child_done and ni_os.path.exists(ni_root + '/enter-child'):
            ni_child_parent_field = field
            ni_child_active = True
            if ni_has_clear_keyword:
                value = renpy.invoke_in_new_context(ni_child, _clear_layers=False)
            else:
                # SDK7 exposes this policy through config, not the newer kwarg.
                saved_layers = config.context_clear_layers
                try:
                    config.context_clear_layers = []
                    value = renpy.invoke_in_new_context(ni_child)
                finally:
                    config.context_clear_layers = saved_layers
            ni_child_active = False
            ni_child_done = True
            ni_mark(['child_returned', ni_case, value])
            return
        if ni_os.path.exists(ni_root + '/release-' + ni_case):
            ni_mark(['fixture_release', ni_case])
            renpy.end_interaction('owned-open-release')
            return
        if ni_driver != 'native' or ni_enter_sent:
            return
        if ni_case == 'nested' and ni_input_delivery == 'legacy_event' and not ni_child_done:
            return
        if ni_key_index < len(ni_text):
            char = ni_text[ni_key_index]
            ni_key.down(None, char)
            ni_key.up(None, char)
            ni_key_index += 1
        elif ni_case != 'nested' or ni_child_done:
            ni_enter_sent = True
            ni_control_enter()
            ni_control_enter(up=True)

    config.periodic_callbacks.append(ni_tick)

    def ni_input(case):
        global ni_case, ni_parent, ni_value, ni_submit, ni_key_index, ni_enter_sent
        global ni_child_active, ni_child_done, ni_background_changes
        ni_case, ni_parent = case, ni_engine.game.context()
        ni_key_index, ni_enter_sent = 0, False
        ni_child_active, ni_child_done = False, False
        ni_background_changes = []
        ni_values[case] = ''
        ni_value = NIValue(case)
        # Keep one custom Enter action through redraws, just like NIValue.
        # A fresh action during typing is a different submission target.
        ni_submit = NISubmit(case) if case.startswith('action_') else None
        if ni_driver == 'native':
            ni_sys.setprofile(ni_profile)
        ni_mark(['ready', case])
        if case == 'nested':
            ni_mark(['nested_mode', case, 'child_before_admission' if ni_input_delivery == 'legacy_event' else 'child_after_edit'])
        kwargs = dict(screen='ni_form') if ni_has_screen else {}
        if case == 'layered':
            renpy.show_screen('ni_form', prompt='Background must stay empty', background=True)
            kwargs['show__layer'] = ni_input_layer
        value = renpy.input('Owned input ' + case, **kwargs)
        background = ni_field('screens') if case == 'layered' else None
        ni_mark(['returned', case, value,
                 None if background is None else background.content,
                 list(ni_background_changes)])
        if case == 'layered':
            renpy.hide_screen('ni_form', layer='screens')
        ni_case = None
        ni_sys.setprofile(None)
        return value

screen ni_form(prompt, background=False):
    modal False
    vbox:
        align (0.5, 0.5)
        text prompt
        input id 'input' properties ni_properties(background)

# SDK6's native input exports use the fixed screen name. Keep its real input
# call and event path; only the owned fixture screen has the legacy name.
init 10:
    screen input(prompt):
        use ni_form(prompt)

label main_menu:
    if ni_driver == 'native':
        jump start
    $ ui.interact()
    jump main_menu

label start:
    python:
        for ni_next_case in ni_selected_cases:
            ni_input(ni_next_case)
        ni_mark(['complete', ni_engine.version_only])
    while True:
        $ renpy.pause(1, hard=True)
