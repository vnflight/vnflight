# Owned nonmodal forms: real InputValue/Enter, no writes to the destination by the runner.
init -10001 python:
    import os as si_os
    import json as si_json
    import renpy as si_engine
    si_engine.safe_mode_checked = True
    config.save_directory = None
    si_root = si_os.environ['OWNED_DIFFERENTIAL_ROOT']
    si_marks = []
    si_values = {}
    def si_mark(value):
        si_marks.append(value)
        temporary = si_root + '/shown-input.json.tmp'
        with open(temporary, 'w') as stream:
            si_json.dump(si_marks, stream)
        if si_os.path.exists(si_root + '/shown-input.json'):
            si_os.remove(si_root + '/shown-input.json')
        si_os.rename(temporary, si_root + '/shown-input.json')
    with open(si_root + '/marks.json', 'w') as stream:
        si_json.dump({'cases': [{'case': 'shown_input', 'complete': False}]}, stream)

init python:
    class SIValue(InputValue):
        default = True
        def __init__(self, key):
            self.key = key
        def get_text(self):
            return si_values.get(self.key, '')
        def set_text(self, text):
            si_values[self.key] = text
        def enter(self):
            si_mark(['confirm', self.key, self.get_text()])
            return 'submitted-' + self.key

screen si_form(key):
    tag owned_form
    vbox:
        align (0.5, 0.5)
        text ('Owned ' + key + ' form')
        input value SIValue(key)

label main_menu:
    $ ui.interact()
    jump main_menu

label start:
    show screen si_form('misc')
    $ si_mark(['ready', 'misc'])
    $ si_return = ui.interact()
    $ si_mark(['returned', 'misc', si_return])
    hide screen si_form
    show screen si_form('pause')
    $ si_mark(['ready', 'pause'])
    $ si_return = renpy.pause()
    $ si_mark(['returned', 'pause', si_return])
    hide screen si_form
    show screen si_form('external')
    $ si_mark(['ready', 'external'])
    $ si_return = renpy.pause()
    $ si_mark(['returned', 'external', si_return])
    hide screen si_form
    show screen si_form('hud')
    $ si_mark(['ready', 'say'])
    'The HUD is passive during this line.'
    menu:
        'Continue past HUD':
            pass
        'Other HUD choice':
            pass
    hide screen si_form
    $ si_mark(['complete', si_values])
    menu:
        'Finish owned form check':
            return
        'Stay here':
            jump start
