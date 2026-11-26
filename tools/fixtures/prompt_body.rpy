# Owned synthetic fixture. No commercial game assets or dialogue.
# Called prompts in a 4:3 game: their own text changes by itself (a clock),
# non-modal and modal; one screen called twice back to back with a new
# question (non-modal and modal, same buttons); a call-screen loop; a modal
# letter whose next page the player turns; options-only screens (no text at
# all) called twice back to back, non-modal and modal, and in a call-screen
# loop; screens shown with `show screen` and answered in a ui.interact() loop
# (non-modal with text, modal dial whose text the answer changes, modal and
# non-modal with buttons only); a modal note with a ticking clock whose page
# the player turns; a shown screen answered in a renpy.pause() loop; a shown
# screen whose only exit is a key, in a ui.interact() loop; a chapter card (a
# called screen with only a timer) right after a choice, twice; a HUD with a
# Return button shown across a choice and the timed pauses after it (the
# HUD re-issued with show screen right before the first);
# a shown screen under a say line, then answered in a ui.interact() loop; a
# screen shown with dissolve, then answered in a renpy.pause() loop; a room
# screen whose buttons Jump (and ui.jumps) in a hard-pause loop; a HUD over a
# click pause reached again by rewind and by load; a room screen whose
# button is Function(renpy.jump) in a hard-pause loop; a HUD whose button
# Calls (Jumps on 6.99, which has no Call) re-shown before a click pause and
# shown after a menu choice before a timed pause; a call_in_new_context
# child showing for its hard pause a screen its parent showed at a line; a
# screen shown for a click pause and kept on the next line, reached again by
# rewind; a door shown for a direct ui.interact(type="pause") whose only exit
# is a Jump (nothing clicks it away), and again under a saybehavior whose
# allow_dismiss vetoes every click; a called question left
# for the game menu (Preferences, History) and back. Each
# question or page reaches the story once, game-menu pages never, each choice
# lands and settles inside its act; frames keep the game's shape.
init -10001 python:
    import os as pb_os
    import json as pb_json
    import renpy as pb_engine
    pb_engine.safe_mode_checked = True
    config.save_directory = None
    with open(pb_os.environ['OWNED_DIFFERENTIAL_ROOT'] + '/marks.json', 'w') as pb_file:
        pb_json.dump({'cases': [{'case': 'prompt_body', 'complete': False}]}, pb_file)

init 1000 python:
    config.screen_width = 800
    config.screen_height = 600

screen pb_road():
    default secs = 0
    add Solid('#183a54')
    text 'Owned question: which road?' align (.5, .2)
    text 'Owned clock [secs]' align (.5, .3)
    timer 0.5 repeat True action SetScreenVariable('secs', secs + 1)
    textbutton 'Owned north' action Return('north') align (.4, .6)
    textbutton 'Owned south' action Return('south') align (.6, .6)

screen pb_gate():
    modal True
    default secs = 0
    add Solid('#203018')
    text 'Owned popup: open the gate?' align (.5, .2)
    text 'Owned countdown [secs]' align (.5, .3)
    timer 0.5 repeat True action SetScreenVariable('secs', secs + 1)
    textbutton 'Owned yes' action Return(True) align (.4, .6)
    textbutton 'Owned no' action Return(False) align (.6, .6)

screen pb_ask(msg):
    add Solid('#183a54')
    text msg align (.5, .2)
    textbutton 'Owned left' action Return('left') align (.4, .6)
    textbutton 'Owned right' action Return('right') align (.6, .6)

screen pb_confirm(msg):
    modal True
    add Solid('#203018')
    text msg align (.5, .2)
    textbutton 'Owned ok' action Return(True) align (.4, .6)
    textbutton 'Owned cancel' action Return(False) align (.6, .6)

screen pb_shop(visit):
    add Solid('#302018')
    text 'Owned shop visit [visit]: buy bread?' align (.5, .2)
    textbutton 'Owned buy' action Return(visit) align (.5, .6)

screen pb_letter():
    modal True
    default page = 1
    add Solid('#203018')
    if page == 1:
        text 'Owned letter page one says hello.' align (.5, .2)
        textbutton 'Owned next page' action SetScreenVariable('page', 2) align (.5, .6)
    else:
        text 'Owned letter page two reveals the secret.' align (.5, .2)
        textbutton 'Owned close letter' action Return(True) align (.5, .6)

screen pb_pick():
    add Solid('#283048')
    textbutton 'Owned same' action Return('same') align (.5, .6)

screen pb_pick_modal():
    modal True
    add Solid('#304028')
    textbutton 'Owned again' action Return('again') align (.5, .6)

screen pb_tap():
    add Solid('#402830')
    textbutton 'Owned tap' action Return(True) align (.5, .6)

screen pb_board():
    add Solid('#302830')
    text 'Owned board: press the plate.' align (.5, .2)
    textbutton 'Owned plate' action Return(True) align (.5, .6)

screen pb_dial():
    modal True
    add Solid('#203040')
    text 'Owned dial reads [pb_dial].' align (.5, .2)
    textbutton 'Owned spin' action Return('spin') align (.5, .6)

screen pb_panel():
    modal True
    add Solid('#283828')
    textbutton 'Owned lever' action Return(True) align (.5, .6)

screen pb_knock():
    add Solid('#382828')
    textbutton 'Owned knock' action Return(True) align (.5, .6)

screen pb_note():
    modal True
    default page = 1
    default secs = 0
    add Solid('#203018')
    text 'Owned note clock [secs]' align (.5, .1)
    timer 0.5 repeat True action SetScreenVariable('secs', secs + 1)
    if page == 1:
        text 'Owned note page one: meet at dawn.' align (.5, .2)
        textbutton 'Owned turn note' action SetScreenVariable('page', 2) align (.5, .6)
    else:
        text 'Owned note page two: bring the key.' align (.5, .2)
        textbutton 'Owned close note' action Return(True) align (.5, .6)

screen pb_door():
    add Solid('#382838')
    text 'Owned pause question: knock on the door?' align (.5, .2)
    textbutton 'Owned knock door' action Return(True) align (.4, .6)
    textbutton 'Owned wait door' action Return(False) align (.6, .6)

screen pb_map():
    add Solid('#302018')
    text 'Owned shown map: press escape to leave.' align (.5, .2)
    key 'K_ESCAPE' action Return('escape')

screen pb_fork(msg):
    add Solid('#183a54')
    text msg align (.5, .2)
    textbutton 'Owned river' action Return('river') align (.4, .6)
    textbutton 'Owned hill' action Return('hill') align (.6, .6)

screen pb_card(title):
    add Solid('#101010')
    text title align (.5, .5)
    timer 2.0 action Return(True)

screen pb_hud():
    text 'Owned hud gold [pb_gold]' align (.9, .05)
    textbutton 'Owned hud map' action Return('map') align (.9, .12)

screen pb_gate_shown():
    add Solid('#283048')
    text 'Owned gate question: open it?' align (.5, .2)
    textbutton 'Owned open gate' action Return(True) align (.5, .6)

screen pb_rooms():
    add Solid('#183a54')
    text 'Owned you are in [pb_room]. Where next?' align (.5, .2)
    textbutton 'Owned go north' action Jump('pb_go_north') align (.4, .6)
    textbutton 'Owned go south' action ui.jumps('pb_go_south') align (.6, .6)

screen pb_door_dissolve():
    add Solid('#382838')
    text 'Owned second door: knock again?' align (.5, .2)
    textbutton 'Owned knock again' action Return(True) align (.5, .6)

screen pb_fn_rooms():
    add Solid('#183a54')
    text 'Owned fn room [pb_room]. Where next?' align (.5, .2)
    textbutton 'Owned fn north' action Function(renpy.jump, 'pb_fn_north') align (.5, .6)

init python:
    # Ren'Py 6.99 has no Call action; its Jump is the same transferring kind.
    pb_bag_action = Call('pb_bag') if hasattr(store, 'Call') else Jump('pb_bag')

screen pb_bag_hud():
    text 'Owned bag hud gold [pb_gold]' align (.9, .05)
    textbutton 'Owned bag hud bag' action pb_bag_action align (.9, .12)

screen pb_cmap():
    add Solid('#203018')
    text 'Owned ctx map: leave?' align (.5, .2)
    textbutton 'Owned ctx leave' action Return(True) align (.5, .6)

screen pb_jump_door():
    add Solid('#283838')
    text 'Owned jump door: go through?' align (.5, .2)
    textbutton 'Owned through jump door' action Jump('pb_jumped') align (.5, .6)

screen pb_veto_door():
    add Solid('#283838')
    text 'Owned vetoed door: go through?' align (.5, .2)
    textbutton 'Owned through vetoed door' action Jump('pb_jumped_veto') align (.5, .6)

init python:
    def pb_never_dismiss():
        return False

screen pb_door_kept():
    add Solid('#382838')
    text 'Owned last door: open it?' align (.5, .2)
    textbutton 'Owned open last door' action Return(True) align (.5, .6)

# A still modal panel over a pause: nothing redraws it, and its modal blocks
# the engine's zero-delay pause timer after a load (6.99 IgnoreLayers on the
# transient layer; 7.x/8.x config.modal_blocks_pause).
screen pb_modal_panel():
    modal True
    add Solid('#203820')
    text 'Owned modal panel: close it?' align (.5, .2)
    textbutton 'Owned close panel' action Return(True) align (.5, .6)

# History where the template has it (7.x/8.x); the 6.99 template has Save.
define pb_history_page = 'history' if renpy.has_screen('history') else 'save'

screen pb_menu_q():
    add Solid('#183a54')
    text 'Owned menu question: east or west?' align (.5, .2)
    textbutton 'Owned options' action ShowMenu('preferences') align (.25, .5)
    textbutton 'Owned history' action ShowMenu(pb_history_page) align (.25, .7)
    textbutton 'Owned east' action Return('east') align (.5, .6)
    textbutton 'Owned west' action Return('west') align (.75, .6)

label main_menu:
    $ ui.interact()
    jump main_menu

label start:
    scene expression Solid('#a04030')
    "Owned line one."
    call screen pb_road
    "Owned road [_return]."
    call screen pb_gate
    "Owned gate [_return]."
    call screen pb_ask('Owned ask one: alpha?')
    call screen pb_ask('Owned ask two: beta?')
    "Owned asked [_return]."
    call screen pb_confirm('Owned confirm one: sell the sword?')
    call screen pb_confirm('Owned confirm two: accept three coins?')
    "Owned confirmed [_return]."
    $ pb_visit = 1
    while pb_visit <= 3:
        call screen pb_shop(pb_visit)
        $ pb_visit += 1
    "Owned shopped."
    call screen pb_letter
    call screen pb_pick
    call screen pb_pick
    "Owned picked [_return]."
    call screen pb_pick_modal
    call screen pb_pick_modal
    "Owned picked modal [_return]."
    $ pb_taps = 0
    while pb_taps < 3:
        call screen pb_tap
        $ pb_taps += 1
    "Owned tapped [pb_taps]."
    show screen pb_board
    $ pb_plates = 0
    while pb_plates < 2:
        $ ui.interact()
        $ pb_plates += 1
    hide screen pb_board
    "Owned plates [pb_plates]."
    $ pb_dial = 0
    show screen pb_dial
    while pb_dial < 2:
        $ ui.interact()
        $ pb_dial += 1
    hide screen pb_dial
    "Owned dial [pb_dial]."
    show screen pb_panel
    $ pb_levers = 0
    while pb_levers < 2:
        $ ui.interact()
        $ pb_levers += 1
    hide screen pb_panel
    "Owned levers [pb_levers]."
    show screen pb_knock
    $ pb_knocks = 0
    while pb_knocks < 2:
        $ ui.interact()
        $ pb_knocks += 1
    hide screen pb_knock
    "Owned knocks [pb_knocks]."
    call screen pb_note
    # Straight into the pause loop: no line between (auto-advance is off
    # from the note's last answer until the doors are done).
    show screen pb_door
    $ pb_doors = 0
    while pb_doors < 2:
        $ renpy.pause()
        $ pb_doors += 1
    hide screen pb_door
    "Owned doors [pb_doors]."
    show screen pb_map
    $ pb_escapes = 0
    while pb_escapes < 2:
        $ ui.interact()
        $ pb_escapes += 1
    hide screen pb_map
    "Owned escapes [pb_escapes]."
    call screen pb_fork('Owned fork one: river or hill?')
    $ pb_way = _return
    call screen pb_card('Owned chapter two')
    "Owned took the [pb_way]."
    call screen pb_fork('Owned fork two: river or hill?')
    $ pb_way = _return
    call screen pb_card('Owned chapter three')
    "Owned then took the [pb_way]."
    # A HUD with a Return button across a line, a choice and the timed
    # pauses after it: no pause waits on it, its text is never story.
    $ pb_gold = 5
    show screen pb_hud
    "Owned the hud is up."
    call screen pb_fork('Owned fork three: river or hill?')
    $ pb_way = _return
    $ pb_gold = 12
    # A scene re-issues its HUD (a new showing, nothing visible changes).
    show screen pb_hud
    pause 1.0
    "Owned crossed the [pb_way]."
    $ renpy.pause(0.5)
    "Owned after the hud pause."
    hide screen pb_hud
    # Shown under a line, then waited on.
    show screen pb_gate_shown
    "Owned the gate is shown."
    $ pb_gates = 0
    while pb_gates < 2:
        $ ui.interact()
        $ pb_gates += 1
    hide screen pb_gate_shown
    # Shown with a transition, then waited on in a pause loop (auto-advance
    # is off from the gate's last answer until the knocks are done).
    # (Ren'Py 6.99 has no `show screen ... with`; the with statement is
    # the same transition interaction.)
    show screen pb_door_dissolve
    with dissolve
    $ pb_knocks2 = 0
    while pb_knocks2 < 2:
        $ renpy.pause()
        $ pb_knocks2 += 1
    hide screen pb_door_dissolve
    "Owned gates [pb_gates], knocks [pb_knocks2]."
    # A room screen whose buttons Jump: each room's text is one question.
    $ pb_room = 'the yard'
    $ pb_moves = 0
label pb_rooms_loop:
    show screen pb_rooms
    $ renpy.pause(hard=True)
    jump pb_rooms_loop
label pb_go_south:
    $ pb_room = 'the south hall'
    jump pb_rooms_loop
label pb_go_north:
    $ pb_moves += 1
    $ pb_room = 'the north hall %d' % pb_moves
    if pb_moves < 2:
        jump pb_rooms_loop
    hide screen pb_rooms
    # Function(renpy.jump) rooms in a hard-pause loop: each room is a question.
    $ pb_room = 'the yard'
    $ pb_fn_moves = 0
label pb_fn_loop:
    show screen pb_fn_rooms
    $ renpy.pause(hard=True)
    jump pb_fn_loop
label pb_fn_north:
    $ pb_fn_moves += 1
    $ pb_room = 'fn north %d' % pb_fn_moves
    if pb_fn_moves < 2:
        jump pb_fn_loop
    hide screen pb_fn_rooms
    # A HUD whose button Calls into a bag: re-shown before a click pause and
    # shown after a menu choice before a timed pause, it is never what the
    # pause waits on and its text is never story.
    $ pb_gold = 3
    "Owned before the bag click."
    show screen pb_bag_hud
    pause
    "Owned past the bag click."
    hide screen pb_bag_hud
    menu:
        "Owned bag left":
            pass
        "Owned bag right":
            pass
    show screen pb_bag_hud
    $ renpy.pause(2.0)
    "Owned after the bag pause."
    hide screen pb_bag_hud
    # A child context shows, for its own pause, a screen its parent showed
    # at a line: the child waits on it.
    show screen pb_cmap
    "Owned the map is up."
    hide screen pb_cmap
    $ renpy.call_in_new_context('pb_ctx')
    "Owned back from the map."
    # A direct ui.interact(type="pause"): the type is only a label, nothing
    # clicks it away, so the door's Jump is what it waits on.
    show screen pb_jump_door
    $ ui.interact(type='pause')
label pb_jumped:
    hide screen pb_jump_door
    "Owned through the jump door."
    # The same under a saybehavior whose allow_dismiss vetoes every click:
    # a click is consumed, the door's Jump is still the only exit.
    show screen pb_veto_door
    $ ui.saybehavior(allow_dismiss=pb_never_dismiss)
    $ ui.interact(type='pause')
label pb_jumped_veto:
    hide screen pb_veto_door
    "Owned through the vetoed door."
    call screen pb_menu_q
    "Owned went [_return]."
    # A HUD over a click pause (auto-advance is off from the east answer):
    # the pause, reached again by rewind and by load, does not wait on the
    # HUD and its text is never story.
    $ pb_gold = 20
    show screen pb_hud
    "Owned the hud waits."
    pause
    "Owned past the hud pause [pb_moves]."
    hide screen pb_hud
    "Owned after."
    # A screen shown for a click pause and kept on the next line: awaited,
    # and awaited again after a rewind onto the pause.
    show screen pb_door_kept
    pause
    "Owned the last door stays."
    hide screen pb_door_kept
    # A load onto a bare pause under a still modal panel replies with the
    # pause held by the panel; the same for a timed pause that
    # config.pause_after_rollback keeps after a load (the engine zeroes its
    # delay there, and the modal blocks that timer as well).
    show screen pb_modal_panel
    pause
    hide screen pb_modal_panel
    "Owned past the modal pause."
    # 6.99 has no such setting (its store config refuses unknown names) and
    # zeroes a timed pause after a load anyway; set the module attribute.
    $ pb_par = getattr(renpy.config, 'pause_after_rollback', False)
    $ renpy.config.pause_after_rollback = True
    show screen pb_modal_panel
    pause 60
    hide screen pb_modal_panel
    $ renpy.config.pause_after_rollback = pb_par
    "Owned past the timed modal pause."
    "Owned the end."
    return

label pb_bag:
    "Owned bag line."
    return

label pb_ctx:
    show screen pb_cmap
    $ renpy.pause(hard=True)
    return
