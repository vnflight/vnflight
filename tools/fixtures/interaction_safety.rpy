# Owned nested-context regression. All marks go to the private test project.
init -10001 python:
    import os as fe_os
    import json as fe_json
    fe_root = fe_os.environ["OWNED_DIFFERENTIAL_ROOT"]
    config.save_directory = None
    # Script-level renpy is renpy.exports; safe-mode startup reads the engine module.
    import renpy as _owned_engine
    _owned_engine.safe_mode_checked = True
    with open(fe_root + "/engine.json", "w") as f:
        fe_json.dump(renpy.version(), f)
    fe_marks = []
    fe_armed = False
    fe_once = False
    import time as fe_time
    def fe_interrupt_choice():
        global fe_once
        if (fe_armed and not fe_once and getattr(_vnf_request, "obs_target", None) is not None):
            fe_once = True
            renpy.call_in_new_context("fe_shop")
    def fe_mark(value):
        fe_marks.append(value)
        with open(fe_root + "/safety.json", "w") as f:
            fe_json.dump(fe_marks, f)
    def fe_item_action(item):
        return item.action if hasattr(item, "action") else item[1]
    with open(fe_root + "/marks.json", "w") as f:
        fe_json.dump({"cases": [{"case": "interaction_safety", "complete": False}]}, f)

init -989 python:
    # Exercise the documented adapter initialization phase in the regular gate.
    _vnf_register_start_labels(("start",))

init python:
    style.fe_popup_frame = Style(style.frame)
    fe_window_modal = tuple(renpy.version_tuple[:2]) >= (7, 4)
    if fe_window_modal:
        style.fe_popup_frame.modal = True

screen fe_custom_choice(items):
    vbox:
        align (0.5, 0.5)
        for n, item in enumerate(items):
            textbutton ("A different caption %s" % n) action fe_item_action(item)

screen fe_modal_frame():
    textbutton "Outside before popup":
        pos (400, 90)
        action Function(fe_mark, "outside before popup")
    textbutton "Covered button":
        pos (100, 180)
        xysize (200, 80)
        action Function(fe_mark, "FORBIDDEN covered button")
    frame:
        style "fe_popup_frame"
        pos (80, 160)
        xysize (260, 120)
        text "Native modal frame"
    textbutton "Outside popup":
        pos (400, 180)
        action Return("outside")

screen fe_side():
    timer 0.01 repeat True action fe_interrupt_action
    vbox:
        xalign 1.0
        textbutton "Shop" action Function(renpy.call_in_new_context, "fe_shop")
        textbutton "Nested story" action Function(renpy.call_in_new_context, "fe_story")
        textbutton "Hard pauses" action Function(renpy.call_in_new_context, "fe_pauses")
        textbutton "Pause policy" action Function(renpy.call_in_new_context, "fe_pause_policy")
        textbutton "Bare pause policy" action Function(renpy.call_in_new_context, "fe_bare_pause_policy")
        textbutton "Arm interruption" action SetVariable("fe_armed", True)
        textbutton "{{x}" action Function(fe_mark, "brace button")
        textbutton "Token race" action Function(fe_mark, "FORBIDDEN token click")
        textbutton "Pointer checks" action Function(renpy.call_in_new_context, "fe_pointer_checks")

init 1000 python:
    # This polls for the deliberately armed race; idle polls must not restart
    # the interaction. Ren'Py clears pending PERIODIC events on restart, so a
    # 10 ms Function timer can starve the 50 ms observation callbacks entirely.
    # SDK6 Function has no implicit restart (or update_screens attribute).
    fe_interrupt_action = Function(fe_interrupt_choice)
    if hasattr(fe_interrupt_action, "update_screens"):
        fe_interrupt_action.update_screens = False
    fe_original_queue_click = _vnf_queue_native_click
    def fe_queue_with_context_roundtrip(action, label, screen, **identity):
        fe_original_queue_click(action, label, screen, **identity)
        if label == "Token race":
            # Same surviving widget and same binding, but a different top
            # interaction intervenes after admission and before execution.
            renpy.call_in_new_context("fe_token_context")
    _vnf_queue_native_click = fe_queue_with_context_roundtrip

label fe_token_context:
    $ _vnf_context_token()
    $ fe_mark("token context visited")
    return

init python:
    def fe_icon_click():
        fe_mark("icon clicked")
    fe_has_dismiss = hasattr(_owned_engine.display.behavior, "DismissBehavior")
    def fe_dismiss_widget():
        if fe_has_dismiss:
            return _owned_engine.display.behavior.DismissBehavior(action=Hide("fe_dismiss_popup"))
        return Null()

screen fe_icon():
    button:
        align (0.5, 0.5)
        xysize (120, 120)
        action Function(fe_icon_click)
        alternate Function(fe_mark, "icon alternate clicked")
        add Solid("#2266bb")
    textbutton "Continue after icon" action Return("icon") align (0.5, 0.8)

screen fe_dismiss_popup():
    zorder 200
    add fe_dismiss_widget()
    textbutton "Close dismiss popup" action Hide("fe_dismiss_popup") align (0.9, 0.1)

screen fe_under_dismiss():
    textbutton "Covered by dismiss" action Return("BAD") align (0.3, 0.5)
    textbutton "Continue after dismiss" action Return("done") align (0.6, 0.5)

screen fe_scrolled_list(popup=None):
    viewport:
        align (0.5, 0.5)
        xysize (500, 140)
        mousewheel True
        vbox:
            for n in range(24):
                textbutton (("Popup inventory row %s" if popup else "Inventory row %s") % n) action Return(n) ysize 40
    if popup == "elsewhere":
        frame:
            style "fe_popup_frame"
            pos (10, 10)
            xysize (200, 80)
            text "Disjoint popup"
    elif popup == "cover":
        frame:
            style "fe_popup_frame"
            align (0.5, 0.5)
            xysize (500, 140)
            text "Covered list"
        textbutton "Close list popup" action Return("closed") align (0.9, 0.1)

screen fe_dismiss_only():
    zorder 200
    add _owned_engine.display.behavior.DismissBehavior(action=Hide("fe_dismiss_only"))

screen fe_grid_list():
    vpgrid:
        cols 1
        align (0.5, 0.5)
        xysize (500, 140)
        mousewheel True
        for n in range(24):
            textbutton ("Grid inventory row %s" % n) action Return(n) ysize 40

label fe_pointer_checks:
    hide screen fe_side
    call screen fe_icon
    $ fe_mark(["icon returned", _return])
    $ fe_mark(["pointer window modal", fe_window_modal])
    call screen fe_modal_frame
    $ fe_mark(["pointer popup returned", _return])
    call screen fe_scrolled_list
    $ fe_mark(["scrolled list returned", _return])
    call screen fe_grid_list
    $ fe_mark(["vpgrid returned", _return])
    call screen fe_scrolled_list("elsewhere")
    $ fe_mark(["list with disjoint popup returned", _return])
    call screen fe_scrolled_list("cover")
    $ fe_mark(["covered list returned", _return])
    $ fe_mark(["dismiss available", fe_has_dismiss])
    if fe_has_dismiss:
        show screen fe_dismiss_popup
        call screen fe_under_dismiss
        $ fe_mark(["dismiss returned", _return])
        show screen fe_dismiss_popup
        menu:
            "Dismiss choice":
                $ fe_mark("dismiss choice selected")
            "Other dismiss choice":
                $ fe_mark("FORBIDDEN other dismiss choice")
        show screen fe_dismiss_only
        call screen fe_under_dismiss
        $ fe_mark(["dismiss only returned", _return])
    $ fe_mark("pointer checks done")
    return

screen fe_shop_screen():
    vbox:
        align (0.5, 0.3)
        text "SHOP"
        textbutton "Buy sword" action Return("buy")
        textbutton "Leave" action Return("leave")

label fe_shop:
    $ fe_mark("shop entered")
    $ fe_shop_return = renpy.call_screen("fe_shop_screen")
    $ fe_mark(["shop returned", fe_shop_return])
    return

label fe_story:
    $ fe_mark("nested story entered")
    "Nested story line."
    $ fe_mark("nested story returned")
    return

label secret_ending:
    $ fe_mark("FORBIDDEN secret ending")
    return

label start:
    # The armed interruption is an autonomous race stimulus, not a held choice.
    $ vnf_player.timed_choices = 'real_time'
    $ vnf_player.timer_start = 'shown'
    show screen fe_side
    menu:
        "One":
            $ fe_mark("outer One")
        "Two":
            $ fe_mark("outer Two")
            menu:
                "Inner A":
                    $ fe_mark("inner A")
                "Inner B":
                    $ fe_mark("inner B")
    hide screen fe_side
    $ fe_custom_result = renpy.display_menu([("Logical A", "alpha"), ("Logical B", "beta")], screen="fe_custom_choice")
    $ fe_mark(["custom choice returned", fe_custom_result])
    $ fe_mark(["window modal", fe_window_modal])
    $ fe_popup_return = renpy.call_screen("fe_modal_frame")
    $ fe_mark(["popup returned", fe_popup_return])
    "Finished owned interaction test."
    return

label fe_pauses:
    $ fe_mark("hard pause entered")
    $ fe_before = fe_time.time()
    $ renpy.pause(8.0, None, None, True)
    $ fe_mark(["hard pause duration", fe_time.time() - fe_before])
    $ _dismiss_pause = False
    $ fe_mark("protected pause entered")
    $ fe_before = fe_time.time()
    $ renpy.pause(8.0)
    $ fe_mark(["protected pause duration", fe_time.time() - fe_before])
    $ _dismiss_pause = True
    return

label fe_pause_policy:
    $ fe_before = fe_time.time()
    $ fe_result = renpy.pause(1.2)
    $ fe_mark(["policy timed", fe_time.time() - fe_before, fe_result])
    $ fe_before = fe_time.time()
    $ fe_result = renpy.pause(1.2, None, None, True)
    $ fe_mark(["policy hard", fe_time.time() - fe_before, fe_result])
    $ _dismiss_pause = False
    $ fe_before = fe_time.time()
    $ fe_result = renpy.pause(1.2)
    $ fe_mark(["policy protected", fe_time.time() - fe_before, fe_result])
    $ _dismiss_pause = True
    show screen fe_pause_native_timeout
    $ fe_before = fe_time.time()
    $ fe_result = renpy.pause(hard=True)
    $ fe_mark(["policy bare hard", fe_time.time() - fe_before, fe_result])
    hide screen fe_pause_native_timeout
    $ _dismiss_pause = False
    show screen fe_pause_native_timeout
    $ fe_before = fe_time.time()
    $ fe_result = renpy.pause()
    $ fe_mark(["policy bare protected", fe_time.time() - fe_before, fe_result])
    hide screen fe_pause_native_timeout
    $ _dismiss_pause = True
    $ fe_before = fe_time.time()
    $ fe_result = renpy.pause(music=10.0)
    $ fe_mark(["policy music without audio", fe_time.time() - fe_before, fe_result])
    if not vnf_player.fast_forward:
        show screen fe_nested_pause_trigger
        $ fe_before = fe_time.time()
        $ fe_result = renpy.pause(1.2)
        $ fe_mark(["policy nested", fe_time.time() - fe_before, fe_result])
        hide screen fe_nested_pause_trigger
    return

screen fe_pause_native_timeout():
    timer 1.2 action Return(False)

screen fe_nested_pause_trigger():
    timer 0.1 action Function(renpy.call_in_new_context, "fe_nested_pause_story")

label fe_nested_pause_story:
    "Dialogue inside the parent pause."
    $ fe_mark("nested pause dialogue completed")
    return

label fe_bare_pause_policy:
    $ fe_before = fe_time.time()
    $ fe_result = renpy.pause()
    $ fe_mark(["bare capped", fe_time.time() - fe_before, fe_result])
    return
