# Owned acceptance idiom for tools/run_playback_preferences_native.py.
# Run only in its fresh private SDK project. Engine checks deliberately use
# explicit raises: Ren'Py 7 can execute with Python optimize=2.
init python:
    def _probe_pref_require(condition, message):
        if not condition:
            raise RuntimeError("playback preference acceptance: " + message)

    def _probe_pref_values():
        prefs = renpy.game.preferences
        return _VNF_NATIVE_DICT_TYPE((name, getattr(prefs, name)) for name in
                                    ("text_cps", "afm_time", "afm_enable", "transitions"))

    def _probe_pref_write(result):
        import json
        with open(config.basedir + "/playback-preferences.json", "w") as stream:
            json.dump(result, stream, indent=2)

    def _probe_pref_reset(mode):
        _vnf_set_config_key("enabled", False, remote=False)
        # Deliberate owned fixture baseline, without acquiring a text_speed
        # claim as the ordinary enabled transition would do.
        vnf_player.enabled = True
        vnf_player.fast_forward = False
        vnf_player.turbo = False
        vnf_player.auto_advance = False
        vnf_player.allow_user_override = True
        vnf_player.dialogue_advance_mode = mode
        vnf_player.reading_cps = 40
        vnf_player.auto_advance_delay = 2.0
        vnf_player.post_action_delay = 0.5
        _vnf_runtime._vnf_auto_advance_active = False
        prefs = renpy.game.preferences
        prefs.text_cps = 30
        prefs.afm_time = 23
        prefs.afm_enable = False
        prefs.transitions = 2
        _probe_pref_require(not _vnf_runtime.preference_claims, "baseline still has claims")
        return _probe_pref_values()

    def _probe_pref_run():
        import sys
        rows = _VNF_NATIVE_LIST_TYPE()
        result = _VNF_NATIVE_DICT_TYPE(status="running", engine=renpy.version_string,
                                      optimize=sys.flags.optimize, cases=rows)
        _probe_pref_write(result)
        try:
            for mode in ("afm", "text", "external"):
                original = _probe_pref_reset(mode)
                _vnf_cmd_fast_forward_on("fast_forward_on", {})
                _probe_pref_require(vnf_player.auto_advance, mode + ": FF did not engage auto")
                _probe_pref_require(renpy.game.preferences.afm_time == (1 if mode == "afm" else 23),
                                    mode + ": incorrect active slider")
                _probe_pref_require(renpy.game.preferences.afm_enable == (mode == "afm"),
                                    mode + ": incorrect active AFM flag")
                if mode != "afm":
                    _probe_pref_require("afm_time" not in _vnf_runtime.preference_claims,
                                        mode + ": non-AFM slider is claimed")
                _vnf_cmd_fast_forward_off("fast_forward_off", {})
                _probe_pref_require(not vnf_player.auto_advance and not _vnf_runtime._vnf_auto_advance_active,
                                    mode + ": borrowed auto survived FF off")
                _probe_pref_require(_probe_pref_values() == original, mode + ": round trip changed preferences")
                _probe_pref_require(not _vnf_runtime.preference_claims, mode + ": round trip leaked claims")
                rows.append(_VNF_NATIVE_DICT_TYPE(mode=mode, case="command_round_trip", values=_probe_pref_values()))

                for preexisting in (False, True):
                    original = _probe_pref_reset(mode)
                    if preexisting:
                        _vnf_set_config_key("auto_advance", True)
                    _vnf_set_config_key("fast_forward", True)
                    if not preexisting:
                        # Same-value command is a real independent choice.
                        _vnf_cmd_auto_advance_on("auto_advance_on", {})
                    _vnf_set_config_key("fast_forward", False)
                    _probe_pref_require(vnf_player.auto_advance and _vnf_runtime._vnf_auto_advance_active,
                                        mode + ": independent auto intent was lost")
                    _vnf_set_config_key("auto_advance", False)
                    _probe_pref_require(_probe_pref_values() == original, mode + ": explicit auto cleanup failed")
                    rows.append(_VNF_NATIVE_DICT_TYPE(mode=mode, case="preexisting_auto" if preexisting else "explicit_auto"))

                for finish in ("fast_forward", "enabled"):
                    _probe_pref_reset(mode)
                    _vnf_set_config_key("fast_forward", True)
                    prefs = renpy.game.preferences
                    prefs.text_cps = 57
                    prefs.afm_time = 31
                    prefs.afm_enable = False
                    _vnf_set_config_key("auto_advance_delay", 0)
                    _vnf_set_config_key("post_action_delay", 0.75)
                    _vnf_cmd_fast_forward_on("fast_forward_on", {})
                    _probe_pref_require(vnf_player.post_action_delay == 0.75,
                                        mode + ": repeated on overwrote pacing edit")
                    _vnf_set_config_key(finish, False, remote=False)
                    _probe_pref_require(prefs.text_cps == 57 and prefs.afm_time == 31 and not prefs.afm_enable,
                                        mode + ": player edits lost on " + finish)
                    _probe_pref_require(vnf_player.auto_advance_delay == 0 and vnf_player.post_action_delay == 0.75,
                                        mode + ": pacing edit lost on " + finish)
                    _probe_pref_require(not _vnf_runtime.preference_claims,
                                        mode + ": release leaked claims on " + finish)
                    rows.append(_VNF_NATIVE_DICT_TYPE(mode=mode, case="player_edit_" + finish, values=_probe_pref_values()))

            _vnf_set_config_key("enabled", False, remote=False)
            result["status"] = "pass"
            _probe_pref_write(result)
            _probe_mark("preferences:passed")
        except Exception as exc:
            result["status"] = "fail"
            result["error"] = _vnf_text(exc)
            _probe_pref_write(result)
            raise

label idiom_playback_preferences:
    $ _probe_pref_run()
    jump probe_end
