init -1500 python:
    import os as fe_os
    import json as fe_json
    fe_phase = fe_os.environ["VNF_PREF_PHASE"]
    fe_root = fe_os.environ["VNF_PREF_ROOT"]
    with open(fe_root + "/engine.json", "w") as f:
        fe_json.dump(renpy.version(), f)
    config.save_directory = None
    config.developer = fe_os.environ.get("VNF_PREF_DEVELOPER") == "1"
    # Script-level renpy is renpy.exports; safe-mode startup reads the engine module.
    import renpy as _owned_engine
    _owned_engine.safe_mode_checked = True
init python:
    def fe_prefs():
        return dict((name, getattr(_preferences, name)) for name in ("afm_enable", "afm_time", "text_cps"))
    def fe_record(name):
        with open(fe_root + "/" + name + ".json", "w") as f:
            fe_json.dump(fe_prefs(), f)
        if fe_os.environ.get('VNF_PREF_RENDERER_PROBE') == '1':
            with open(fe_root + "/" + fe_phase + ".renderer.json", "w") as f:
                fe_json.dump(dict(renderer=renpy.get_renderer_info()['renderer']), f)
label main_menu:
    return
label start:
    if fe_phase == "baseline":
        $ _preferences.afm_enable = False
        $ _preferences.afm_time = 0
        $ _preferences.text_cps = 30
        $ renpy.persistent.update(True)
        $ fe_record("baseline")
        $ fe_os._exit(0)
    elif fe_phase == "crash":
        python:
            vnf_player.enabled = True
            _vnf_pref_claim("owned", "afm_enable", True, 100)
            _vnf_pref_claim("owned", "afm_time", 6, 100)
            _vnf_pref_claim("owned", "text_cps", 0, 100)
            # A player's edit after the shim claim must persist too.
            _preferences.text_cps = 41
            fe_record("agent-live")
            renpy.persistent.update(True)
            fe_record("after-persist-live")
            fe_os._exit(3)
    else:
        $ fe_record(fe_phase)
        $ fe_os._exit(0)
