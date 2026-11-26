# Owned isolated fixture for root-operated public CLI acceptance. Not launched by author.
# Copy alongside the exact candidate shim in a private runner project.
# VNF_H4_CASE=reader: first act Sword must fire Sword, never Potion.
# VNF_H4_CASE=computed: first act must refuse changed binding after hover;
# after fresh public state, a new-nonce act Sword must fire Sword exactly once.
init python:
    import os as _h4_os
    import json as _h4_json
    _h4_case = _h4_os.environ.get("VNF_H4_CASE", "reader")
    _h4_marks = []

    def _h4_mark(value):
        _h4_marks.append(value)
        path = _h4_os.path.join(config.basedir, "probe", "target-hover.json")
        if not _h4_os.path.isdir(_h4_os.path.dirname(path)):
            _h4_os.makedirs(_h4_os.path.dirname(path))
        with open(path, "w") as stream:
            stream.write(_h4_json.dumps(dict(case=_h4_case, marks=_h4_marks)))

    def _h4_use_current():
        value = renpy.current_screen().scope["selected"]
        _h4_mark("use:" + value)
        return value

    def _h4_use_argument(value):
        _h4_mark("use:" + value)
        return value

screen owned_target_hover():
    default selected = "Potion"
    vbox:
        xpos 100
        ypos 120
        text selected
        if _h4_case == "computed":
            textbutton "Sword":
                hovered [Function(_h4_mark, "target-hover"), SetScreenVariable("selected", "Sword")]
                action Function(_h4_use_argument, selected)
        else:
            textbutton "Sword":
                hovered [Function(_h4_mark, "target-hover"), SetScreenVariable("selected", "Sword")]
                action Function(_h4_use_current)
        textbutton "Other":
            hovered Function(_h4_mark, "other-hover")
            unhovered Function(_h4_mark, "other-unhovered")
            action NullAction()

label splashscreen:
    return

label start:
    $ vnf_player.enabled = True
    $ _h4_mark("initial:Potion")
    call screen owned_target_hover
    $ _h4_mark("return:" + str(_return))
    pause
