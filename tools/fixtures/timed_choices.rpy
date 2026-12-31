# Owned timer fixture. Every game timer wins only after native time elapses.
init -10001 python:
    import os as tc_os
    import json as tc_json
    import renpy as tc_engine
    tc_engine.safe_mode_checked = True
    config.save_directory = None
    tc_root = tc_os.environ['OWNED_DIFFERENTIAL_ROOT']
    tc_phases = ('menu', 'countdown', 'call_screen', 'transition_screen', 'choice_screen', 'legacy_ui',
                 'if_countdown', 'if_no_else_countdown', 'function_countdown')
    tc_index = 0
    tc_phase = None
    tc_count = 12
    def tc_mark(name, value=None):
        # Evidence outlives save/load/rollback; game-store lists do not.
        try:
            with open(tc_root + '/safety.json') as previous:
                marks = tc_json.load(previous)
        except IOError:
            marks = []
        marks.append(dict(name=name, value=value))
        with open(tc_root + '/safety.json', 'w') as output:
            tc_json.dump(marks, output)
    with open(tc_root + '/marks.json', 'w') as output:
        tc_json.dump({'cases': [{'case': 'interaction_safety', 'complete': False}]}, output)
    with open(tc_root + '/engine.json', 'w') as output:
        tc_json.dump(renpy.version(), output)

init 1000 python:
    _vnf_set_timer_description('tc_timeout', 'The game takes its timeout branch')
    def tc_ordinary_timeout(phase):
        tc_mark('ordinary native timer', dict(phase=phase,
            kind=renpy.current_interact_type(), timed=_vnf_timed_metadata()))
        if phase == 'pause':
            return True
    tc_ticks = {}
    def tc_held_tick():
        if tc_phase in tc_phases and tc_ticks.get(tc_phase, 0) < 5:
            tc_ticks[tc_phase] = tc_ticks.get(tc_phase, 0) + 1
            if tc_ticks[tc_phase] == 5:
                tc_mark('decision survived five ticks', tc_phase)
                if tc_phase.startswith(('if_', 'function_')):
                    # 12: held from its first tick; 1: ran until If() gave its Jump.
                    tc_mark('if countdown at five ticks', dict(phase=tc_phase, count=tc_count))
    def tc_count_down():
        # A clock the game keeps in its own code, as a puzzle screen does.
        global tc_count
        tc_count -= 1
        if tc_count <= 0:
            renpy.jump('tc_timeout')
    # Five ticks span at least four seconds, beyond the three-second timeout.
    _register_periodic(tc_held_tick, 1.0)

screen tc_ordinary(phase):
    timer 3.0 action Function(tc_ordinary_timeout, phase)

screen tc_checkpoint_alarm():
    timer 3.0 action Jump('tc_checkpoint_timeout')

screen tc_alarm():
    timer 3.0 action Jump('tc_timeout')

screen tc_countdown():
    timer .25 repeat True action SetVariable('tc_count', tc_count - 1)
    text 'Countdown [tc_count]'
    if tc_count <= 0:
        timer .01 action Jump('tc_timeout')

# The If() countdowns: the cookbook form with an explicit else, and the form
# without one, whose If() returns None until the last tick.
screen tc_if_countdown():
    timer .25 repeat True action If(tc_count > 0, SetVariable('tc_count', tc_count - 1), Jump('tc_timeout'))
    text 'If countdown [tc_count]'

screen tc_if_no_else_countdown():
    timer .25 repeat True action [SetVariable('tc_count', tc_count - 1), If(tc_count <= 1, Jump('tc_timeout'))]
    text 'If countdown without else [tc_count]'

screen tc_function_countdown():
    timer .25 repeat True action Function(tc_count_down)
    text 'Function countdown [tc_count]'

screen tc_call():
    modal True
    frame:
        vbox:
            text 'Timed called screen'
            textbutton 'Do not pick this' action Return('picked')
    timer 3.0 action Jump('tc_timeout')

screen tc_choice(items):
    vbox:
        for item in items:
            textbutton item[0] action item[1]
    timer 3.0 action Jump('tc_timeout')

screen tc_transition():
    vbox:
        text 'The timer or the button closes this screen'
        textbutton 'Do not pick this' action Return('picked')
    timer 3.0 action Return('elapsed')

screen tc_idle():
    modal True
    text 'Only the timer can close this screen'
    timer 3.0 action Return('elapsed')

label start:
    'Begin timed checks.'
    show screen tc_ordinary('say')
    'Ordinary say timer.'
    hide screen tc_ordinary
    show screen tc_ordinary('pause')
    pause
    hide screen tc_ordinary
    if vnf_player.timed_choices in ('hold', 'auto') or vnf_player.timer_start == 'observed':
        # Nothing to pick: the timer runs without being offered as a choice.
        call screen tc_idle
        $ tc_mark('idle timer ended', _return)
    jump tc_checkpoint

label tc_checkpoint:
    $ tc_phase = None
    'Timed checkpoint ready.'
    if vnf_player.timed_choices in ('hold', 'auto'):
        $ tc_phase = 'checkpoint'
        show screen tc_checkpoint_alarm
        menu:
            'Do not pick the checkpoint timer':
                jump tc_picked
    jump tc_next

label tc_checkpoint_timeout:
    hide screen tc_checkpoint_alarm
    $ tc_mark('held checkpoint timeout')
    jump tc_next

label tc_next:
    hide screen tc_alarm
    hide screen tc_countdown
    hide screen tc_if_countdown
    hide screen tc_if_no_else_countdown
    hide screen tc_function_countdown
    if tc_index >= len(tc_phases):
        $ tc_phase = None
        $ tc_mark('finished')
        'Owned timed-choice checks finished.'
    else:
        $ tc_phase = tc_phases[tc_index]
        $ tc_mark('phase entered', tc_phase)
        if tc_phase == 'menu':
            show screen tc_alarm
            menu:
                'Do not auto-pick this':
                    jump tc_picked
        elif tc_phase == 'countdown':
            $ tc_count = 12
            show screen tc_countdown
            menu:
                'Do not pick countdown':
                    jump tc_picked
        elif tc_phase in ('if_countdown', 'if_no_else_countdown', 'function_countdown'):
            $ tc_count = 12
            $ renpy.show_screen('tc_' + tc_phase)
            menu:
                'Do not pick this countdown':
                    jump tc_picked
        elif tc_phase == 'call_screen':
            call screen tc_call
            jump tc_picked
        elif tc_phase == 'transition_screen':
            # Schedule the transition for the called screen's interaction.
            # SDK6 does not accept a `with` clause on `call screen`.
            $ renpy.transition(dissolve)
            call screen tc_transition
            if _return == 'elapsed':
                jump tc_timeout
            jump tc_picked
        elif tc_phase == 'choice_screen':
            $ renpy.display_menu([('Do not pick custom choice', 'picked')], screen='tc_choice')
            jump tc_picked
        else:
            python:
                ui.timer(3.0, action=Jump('tc_timeout'))
                ui.menu([('Do not pick legacy choice', 'picked')])
                ui.interact(type='menu')
            jump tc_picked

label tc_timeout:
    $ tc_mark('native timeout', tc_phase)
    $ tc_index += 1
    jump tc_next

label tc_picked:
    $ tc_mark('unexpected pick', tc_phase)
    'A timer test unexpectedly picked a control.'
