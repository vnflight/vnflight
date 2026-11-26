# Owned fixture: sequential choices and actions that remain on the native stack.
init -10001 python:
    import os as ni_os
    import json as ni_json
    ni_root = ni_os.environ["OWNED_DIFFERENTIAL_ROOT"]
    config.save_directory = None
    # Script-level renpy is renpy.exports; safe-mode startup reads the engine module.
    import renpy as _owned_engine
    _owned_engine.safe_mode_checked = True
    ni_marks = []
    def ni_mark(value):
        ni_marks.append(value)
        with open(ni_root + "/safety.json", "w") as output:
            ni_json.dump(ni_marks, output)
    with open(ni_root + "/marks.json", "w") as output:
        ni_json.dump({"cases": [{"case": "interaction_safety", "complete": False}]}, output)
    def ni_invoke():
        ni_mark("invoke entered")
        value = renpy.call_screen("ni_child")
        ni_mark(["invoke returned", value])
    def ni_invoke_then_fail():
        renpy.invoke_in_new_context(renpy.call_screen, "ni_child")
        ni_mark("late failure")
        raise Exception("Owned action failed after child context returned")
    def ni_bad_text():
        if renpy.predicting():
            return "Prediction placeholder"
        ni_mark("render failure")
        raise Exception("Owned menu failed on its first render")

init 1001 python:
    with open(ni_root + "/pointer.json", "w") as output:
        ni_json.dump({"move_host_pointer": vnf_player.move_host_pointer}, output)

screen ni_side():
    vbox:
        xalign 1.0
        textbutton "Open menu" action ShowMenu("ni_menu")
        textbutton "Open context" action Function(renpy.invoke_in_new_context, ni_invoke)
        textbutton "Open then fail" action Function(ni_invoke_then_fail)
        textbutton "Broken menu" action ShowMenu("ni_broken")

screen ni_broken():
    tag menu
    text ni_bad_text()

screen ni_menu():
    tag menu
    modal True
    vbox:
        align (0.5, 0.5)
        text "Owned game menu"
        textbutton "Menu back" action Return()

screen ni_child():
    modal True
    vbox:
        align (0.5, 0.5)
        text "Owned child context"
        textbutton "Context back" action Return("back")

label start:
    show screen ni_side
    "Opening line."
    menu:
        "Deep":
            $ ni_mark("Deep")
            menu:
                "Deep A":
                    $ ni_mark("Deep A")
                "Deep B":
                    $ ni_mark("Deep B")
        "Shallow":
            $ ni_mark("Shallow")
    menu:
        "Next X":
            $ ni_mark("Next X")
        "Next Y":
            $ ni_mark("Next Y")
    "Done line."
    return
