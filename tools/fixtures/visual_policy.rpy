# Owned synthetic fixture. No commercial game assets or dialogue.
init -10001 python:
    import os as vp_os
    import json as vp_json
    import renpy as vp_engine
    vp_engine.safe_mode_checked = True
    config.save_directory = None
    with open(vp_os.environ['OWNED_DIFFERENTIAL_ROOT'] + '/marks.json', 'w') as vp_file:
        vp_json.dump({'cases': [{'case': 'visual_policy', 'complete': False}]}, vp_file)

init -989 python:
    _vnf_register_visual_screen('vp_map', kind='map')
    _vnf_register_visual_screen('vp_terminal', kind='terminal')
    _vnf_register_visual_screen('vp_stream', kind='terminal')
    _vnf_register_visual_screen('vp_long_terminal', kind='terminal', stages=2)
    _vnf_register_visual_screen('vp_loop_terminal', kind='terminal', stages=2)
    _vnf_register_visual_screen('vp_closing_terminal', kind='terminal', stages=2)
    _vnf_register_overlay_screen('vp_closing_terminal', blocking=False, retain_generation=True)
    _vnf_register_overlay_screen('vp_stream', blocking=False, retain_generation=True)
    _vnf_register_visual_screen('vp_pages', kind='terminal',
        sample_ready=lambda row: vp_page_ready,
        revision=lambda row: str(vp_page))
    _vnf_register_overlay_screen('vp_pages', blocking=False, retain_generation=True)

default vp_more = False
default vp_final = False
default vp_page_ready = False
default vp_page_late = False
default vp_page = 0

screen vp_stream():
    add Solid('#102018')
    vbox:
        align (.5, .5)
        text 'Owned first signal.'
        if vp_more:
            text 'Owned later signal.'
    timer 3.0 action SetVariable('vp_more', True)

screen vp_map():
    modal True
    add Solid('#183a54')
    text 'OWNED MAP' align (.5, .15)
    add Solid('#e0c080', xsize=16, ysize=16) at vp_pulse
    hbox:
        align (.5, .5)
        spacing 80
        text 'NORTH'
        text 'SOUTH'
    textbutton 'Open owned terminal' action Return(True) align (.5, .8)
    textbutton 'Check owned settling' action Return('settling') align (.5, .9)
    textbutton 'Check owned looping terminal' action Return('looping') align (.5, .7)
    textbutton 'Check owned closing terminal' action Return('closing') align (.5, .6)
    textbutton 'Check owned sparse pages' action Return('pages') align (.5, .3)

transform vp_pulse:
    alpha .3
    linear .3 alpha 1.0
    linear .3 alpha .3
    repeat

screen vp_loop_terminal():
    modal True
    add Solid('#102018')
    text 'Owned populated terminal with a pulsing indicator.' align (.5, .45)
    add Solid('#e0c080', xsize=16, ysize=16) at vp_pulse
    textbutton 'Close owned looping terminal' action Return(True) align (.5, .8)

screen vp_terminal():
    modal True
    add Solid('#102018')
    text 'OWNED TERMINAL' align (.5, .15)
    text '{cps=35}Owned signal acquired.\nOwned channel verified.\nOwned link ready.{/cps}' align (.5, .45)
    textbutton 'Close owned terminal' action Return(True) align (.5, .8)

label main_menu:
    $ ui.interact()
    jump main_menu

label start:
    call screen vp_map
    if _return == 'pages':
        jump vp_pages_case
    if _return == 'closing':
        show screen vp_closing_terminal
        $ renpy.pause(15.0, hard=True)
        $ _vnf_finish_visual_view('vp_closing_terminal')
        hide screen vp_closing_terminal
        call screen vp_map
        return
    if _return == 'settling':
        jump vp_settling
    if _return == 'looping':
        call screen vp_loop_terminal
        call screen vp_map
        return
    call screen vp_terminal
    call screen vp_map
    show screen vp_stream
    $ renpy.pause(6.0, hard=True)
    hide screen vp_stream
    call screen vp_map
    return

image vp_backdrop = Solid('#183a54')

transform vp_fade_in:
    alpha 0.0
    linear 1.5 alpha 1.0

screen vp_overlay_launcher():
    timer .5 action Show('vp_room_overlay')

screen vp_room_overlay():
    frame:
        at vp_fade_in
        align (.5, .5)
        xsize 600
        ysize 180
        background Solid('#e0c080')
        text 'OWNED ROOM OVERLAY' color '#102018' align (.5, .5)

screen vp_long_terminal():
    modal True
    add Solid('#102018')
    text 'Owned first signal.\nOwned second signal.\nOwned completed transmission.' slow_cps 12 align (.5, .45)
    textbutton 'Close owned long terminal' action Return(True) align (.5, .8)

label vp_settling:
    scene vp_backdrop
    show screen vp_overlay_launcher
    $ renpy.pause(4.0, hard=True)
    hide screen vp_overlay_launcher
    hide screen vp_room_overlay
    call screen vp_long_terminal
    call screen vp_map
    return


screen vp_closing_terminal():
    add Solid('#102018')
    add Solid('#e0c080', xsize=16, ysize=16) at vp_pulse
    vbox:
        align (.5, .5)
        text 'Owned opening transmission.'
        if vp_final:
            text 'Owned closing transmission after the sample deadline.'
    timer 12.0 action SetVariable('vp_final', True)

screen vp_pages():
    add Solid('#102018')
    vbox:
        align (.5, .5)
        text 'Owned sparse page [vp_page]'
        if vp_page_ready:
            text 'Owned substantive visible transmission.'
        if vp_page_late:
            text 'Owned final row before page replacement.'

label vp_pages_case:
    show screen vp_pages
    $ renpy.pause(12.0, hard=True)
    $ vp_page_ready = True
    $ renpy.pause(3.0, hard=True)
    $ vp_page_late = True
    $ renpy.pause(1.5, hard=True)
    $ _vnf_finish_visual_view('vp_pages')
    # Clear/reuse the same screen; no hide/show to accidentally reset policy.
    $ vp_page += 1
    $ vp_page_ready = False
    $ vp_page_late = False
    $ renpy.pause(12.0, hard=True)
    $ vp_page_ready = True
    $ renpy.pause(3.0, hard=True)
    $ vp_page_late = True
    $ renpy.pause(1.5, hard=True)
    $ _vnf_finish_visual_view('vp_pages')
    hide screen vp_pages
    call screen vp_map
    return
