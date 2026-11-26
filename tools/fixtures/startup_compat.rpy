# Owned adapter-init and first-redraw compatibility fixture.
init -10001 python:
    import os as sc_os
    import json as sc_json
    sc_root = sc_os.environ["OWNED_DIFFERENTIAL_ROOT"]
    config.save_directory = None
    # Script-level renpy is renpy.exports; safe-mode startup reads the engine module.
    import renpy as _owned_engine
    _owned_engine.safe_mode_checked = True
    with open(sc_root + "/engine.json", "w") as f:
        sc_json.dump(renpy.version(), f)
    with open(sc_root + "/marks.json", "w") as f:
        sc_json.dump({"cases": [{"case": "startup_compat", "complete": False}]}, f)

init -989 python:
    _vnf_register_start_labels(("adapter_start",))

init 1001 python:
    sc_redraws = 0
    sc_overlay = _vnf_button_outline_overlay
    def sc_observe_overlay():
        global sc_redraws
        sc_redraws += 1
        return sc_overlay()
    config.overlay_functions = [sc_observe_overlay if fn is sc_overlay else fn for fn in config.overlay_functions]

label main_menu:
    return

label start:
    scene black
    with None
    $ renpy.pause(0.2)
    python:
        with open(sc_root + "/startup.json", "w") as f:
            sc_json.dump({"redraws": sc_redraws, "enabled": vnf_player.enabled,
                          "labels": list(vnf_player.start_labels)}, f)
    call screen sc_idle
    return

label adapter_start:
    jump start

screen sc_idle():
    text "Startup and redraw complete" align (0.5, 0.5)
