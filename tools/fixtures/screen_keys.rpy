# Owned synthetic fixture. No commercial game assets or dialogue.
# Called screens whose only exit is a key binding: Enter, Space, Escape and
# the `dismiss` keymap name, plus a modal screen bound to `game_menu`. Each is
# an act-able key control and each act settles. The last screen's only exit
# is a modifier chord, which stays informational: advance says so plainly.
init -10001 python:
    import os as sk_os
    import json as sk_json
    import renpy as sk_engine
    sk_engine.safe_mode_checked = True
    config.save_directory = None
    with open(sk_os.environ['OWNED_DIFFERENTIAL_ROOT'] + '/marks.json', 'w') as sk_file:
        sk_json.dump({'cases': [{'case': 'screen_keys', 'complete': False}]}, sk_file)

screen sk_enter():
    add Solid('#203018')
    text 'Owned press enter to open the door.' align (.5, .2)
    key 'K_RETURN' action Return('enter')

screen sk_space():
    add Solid('#183a54')
    text 'Owned press space to ring the bell.' align (.5, .2)
    key 'K_SPACE' action Return('space')

screen sk_escape():
    add Solid('#302018')
    text 'Owned press escape to leave the map.' align (.5, .2)
    key 'K_ESCAPE' action Return('escape')

screen sk_dismiss():
    add Solid('#283048')
    text 'Owned click or press enter to continue.' align (.5, .2)
    key 'dismiss' action Return('dismiss')

screen sk_menu_key():
    modal True
    add Solid('#304028')
    text 'Owned journal: press escape to close.' align (.5, .2)
    key 'game_menu' action Return('closed')

screen sk_chord():
    add Solid('#402830')
    text 'Owned press shift and enter to finish.' align (.5, .2)
    key 'shift_K_RETURN' action Return('chord')

label main_menu:
    $ ui.interact()
    jump main_menu

label start:
    scene expression Solid('#a04030')
    "Owned line one."
    call screen sk_enter
    "Owned door [_return]."
    call screen sk_space
    "Owned bell [_return]."
    call screen sk_escape
    "Owned map [_return]."
    call screen sk_dismiss
    "Owned card [_return]."
    call screen sk_menu_key
    "Owned journal [_return]."
    call screen sk_chord
    "Owned after [_return]."
    return
