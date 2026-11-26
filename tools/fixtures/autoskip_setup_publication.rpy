# Owned single-choice setup fixture; no commercial script content.
default probe_setup_flag = 0
default probe_setup_clicks = 0

init python:
    def probe_setup_augment(ctx):
        if any(c.get("label") == "Owned Continue" for c in ctx["choices"]):
            if "MODE" == "presets":
                ctx["pre_sets"][1] = [("probe_setup_flag", 1)]
            else:
                ctx["pre_resolve_steps"][1] = [
                    {"type": "click_button", "label": "Owned setup", "delay": .1},
                    {"type": "wait", "duration": .1}]
        return ctx

    def probe_setup_click():
        global probe_setup_flag, probe_setup_clicks
        probe_setup_clicks += 1
        probe_setup_flag = 1
        _probe_mark("setup:clicked")

screen probe_setup_control():
    zorder 100
    textbutton "Owned setup" action Function(probe_setup_click) xalign .1 yalign .1

label idiom_setup_MODE:
    $ _vnf_set_config_key("fast_forward", False)
    $ _vnf_set_config_key("auto_advance", False)
    $ vnf_player.auto_skip_single_choice = True
    $ vnf_player.allow_user_override = True
    $ vnf_player.post_action_delay = .2
    $ vnf_player.pacing = "off"
    $ vnf_player.pre_resolve_enabled = True
    $ _vnf_add_menu_augmenter(probe_setup_augment)
    if "MODE" == "steps":
        show screen probe_setup_control
    $ _probe_mark("setup:entered")
    menu:
        "Owned Continue":
            $ _probe_mark("setup:branch:%s:%s" % (probe_setup_flag, probe_setup_clicks))
    hide screen probe_setup_control
    "Owned setup witness completed."
    jump probe_end
