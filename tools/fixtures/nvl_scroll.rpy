# Owned fixture: long choice menu and NVL inside non-focusable or draggable viewports.
init -10001 python:
    import os as sc_os
    import json as sc_json
    import sys as sc_sys
    import atexit as sc_atexit
    sc_root = sc_os.environ["OWNED_DIFFERENTIAL_ROOT"]
    with open(sc_root + "/driver.json") as sc_options_stream:
        sc_mode = sc_json.load(sc_options_stream)["nvl_mode"]
    assert set(sc_mode) == set(["draggable", "vpgrid", "empty_focus"])
    assert all(type(value) is bool for value in sc_mode.values())
    sc_drag = sc_mode["draggable"]
    sc_grid = sc_mode["vpgrid"]
    sc_empty_focus = sc_mode["empty_focus"]
    config.save_directory = None
    # Script-level renpy is renpy.exports; safe-mode startup reads the engine module.
    import renpy as _owned_engine
    _owned_engine.safe_mode_checked = True
    e3_marks = []
    def e3_mark(value):
        e3_marks.append(value)
        f = open(sc_root + "/safety.json", "w")
        sc_json.dump(e3_marks, f)
        f.close()
    f = open(sc_root + "/marks.json", "w")
    sc_json.dump({"cases": [{"case": "interaction_safety", "complete": False}]}, f)
    f.close()
    sc_obs = {}
    sc_phase = 0
    sc_grid_primed = False
    sc_profile_active = False
    sc_previous_profile = None
    sc_adjustment_change_code = None

    def sc_write_obs():
        f = open(sc_root + "/scroll_obs.json", "w")
        try:
            sc_json.dump(sc_obs, f)
        finally:
            f.close()

    def sc_profile(frame, event, returned):
        if event != "return" or frame.f_code is not sc_adjustment_change_code:
            return
        if _vnf_request.obs_start is None or _vnf_request.is_input:
            return
        adjustment = frame.f_locals.get("self")
        for screen_name in ("choice", "nvl"):
            row = sc_obs.get(screen_name)
            if row is None or row["phase"] != sc_phase:
                continue
            # get_widget can build an unrendered screen. Observation must only
            # inspect the viewport already owned by the current native screen.
            screen = _owned_engine.display.screen.get_screen(screen_name)
            viewport = getattr(screen, "widgets", {}).get("cvp")
            if viewport is None or adjustment is not viewport.yadjustment:
                continue
            if adjustment.value > row["max"]:
                # A delayed observation callback can scroll and finish the
                # choice before the next 50 ms timer. Record the actual native
                # write, without manufacturing timer/focus/scroll-claim samples.
                row["max"] = adjustment.value
                sc_write_obs()

    def sc_start_observer():
        global sc_profile_active, sc_previous_profile, sc_adjustment_change_code
        assert not sc_profile_active
        sc_previous_profile = sc_sys.getprofile()
        assert sc_previous_profile is None, "The scroll fixture must not replace another profiler"
        method = _owned_engine.display.behavior.Adjustment.change
        function = getattr(method, "__func__", getattr(method, "im_func", method))
        sc_adjustment_change_code = getattr(function, "__code__", getattr(function, "func_code", None))
        assert sc_adjustment_change_code is not None
        sc_profile_active = True
        sc_sys.setprofile(sc_profile)

    def sc_stop_observer():
        global sc_profile_active
        if sc_profile_active:
            sc_sys.setprofile(sc_previous_profile)
            sc_profile_active = False

    sc_atexit.register(sc_stop_observer)

    def sc_rec(screen_name):
        global sc_grid_primed
        try:
            vp = renpy.get_widget(screen_name, "cvp")
            if vp is None:
                return
            adj = vp.yadjustment
            if sc_grid and screen_name == "nvl" and sc_phase == 1 and not sc_grid_primed:
                if adj.range <= 0:
                    return
                # Establish a native starting position with the requested cell
                # at the lower edge. The act must correct its visibility using
                # the VPGrid adjustment, then retain that claim until it runs.
                sc_grid_primed = True
                adj.change(max(0, adj.range - 40))
                return
            key = screen_name
            row = sc_obs.setdefault(key, {"max": 0, "range": 0, "samples": 0, "last": 0, "phase": sc_phase})
            row["max"] = max(row["max"], adj.value)
            row["range"] = adj.range
            row["last"] = adj.value
            target = renpy.get_widget(screen_name, "sc_target")
            row["target_present"] = target is not None
            row["target_focused"] = any(f.widget is target for f in _owned_engine.display.focus.focus_list)
            row["focus_count"] = len(_owned_engine.display.focus.focus_list)
            claim = getattr(_vnf_request, "scroll_claim", None)
            active_claim = bool(claim and claim.get("adj") is adj)
            row["claim_lost_while_pending"] = row.get("claim_lost_while_pending", False) or bool(
                row.get("claim_seen") and claim is None and _vnf_request.obs_start is not None)
            row["claim_seen"] = row.get("claim_seen", False) or active_claim
            row["claim_samples"] = row.get("claim_samples", 0) + int(active_claim)
            if (sc_grid and screen_name == "nvl" and sc_phase == 1
                    and active_claim and row["claim_samples"] >= 2):
                # This case proves retention, not just a transient scroll.
                # Release public pacing only after two real timer samples;
                # a late first executor callback must not skip the scenario.
                vnf_player.choice_delay_offset_scroll = 0
                vnf_player.choice_delay_offset_no_scroll = 0
            row["viewport_kind"] = type(vp).__name__
            row["samples"] += 1
            sc_write_obs()
        except Exception as exc:
            sc_obs["error"] = repr(exc)
            sc_write_obs()

init 500:
    screen choice(items):
        window:
            xalign 0.5
            yalign 0.5
            viewport id "cvp":
                scrollbars "vertical"
                ysize 200
                xsize 500
                draggable sc_drag
                mousewheel True
                vbox:
                    for caption, action, chosen in items:
                        if action:
                            textbutton caption action action
                        else:
                            text caption
        # Observation must not restart the interaction. Older engines clear
        # queued PERIODIC events on restart, so a slow draw plus this sampler
        # could otherwise starve the very executor being measured.
        timer 0.05 repeat True action Function(sc_rec, "choice", _update_screens=False)

    screen nvl(dialogue, items=None):
        window:
            xalign 0.5
            yalign 0.3
            if sc_grid:
                vpgrid id "cvp":
                    cols 1
                    scrollbars "vertical"
                    ysize 220
                    xsize 700
                    draggable sc_drag
                    mousewheel True
                    yinitial 0.0
                    # VPGrid requires uniform cells; its menu-only variant
                    # deliberately uses equally sized buttons, not NVL text.
                    if items:
                        for caption, action, chosen in items:
                            if action:
                                button id ("sc_target" if caption == "NVL opt 13" else "sc_choice_" + caption):
                                    action action
                                    ysize 44
                                    text caption
                            else:
                                text caption
            else:
                viewport id "cvp":
                    scrollbars (None if sc_empty_focus and sc_phase == 1 else "vertical")
                    ysize 220
                    xsize 700
                    draggable sc_drag
                    mousewheel True
                    yinitial 0.0
                    vbox:
                        for d in dialogue:
                            $ sc_what = d.what if hasattr(d, "what") else d[1]
                            $ sc_wid = d.what_id if hasattr(d, "what_id") else d[3]
                            text sc_what id sc_wid
                        if items:
                            for caption, action, chosen in items:
                                if action:
                                    button id ("sc_target" if caption == "NVL opt 13" else "sc_choice_" + caption):
                                        action action
                                        text caption
                                else:
                                    text caption
        timer 0.05 repeat True action Function(sc_rec, "nvl", _update_screens=False)

define sc_n = Character(None, kind=nvl)

label start:
    python:
        vnf_player.auto_advance = False
        # These native timers measure scrolling; holding them would suppress
        # the observer itself. Timer hold semantics have their own fixture.
        vnf_player.timed_choices = 'real_time'
        vnf_player.timer_start = 'shown'
        vnf_player.nvl_auto_scroll = True
        vnf_player.nvl_auto_scroll_delay = 0.1
        vnf_player.nvl_auto_scroll_speed = 5000
        vnf_player.choice_delay_speed_scroll = 0
        vnf_player.choice_delay_speed_no_scroll = 0
        # The VPGrid timer releases this hold after observing the scroll claim.
        # The unchanged 90 s observation deadline still bounds a broken case.
        vnf_player.choice_delay_offset_scroll = 91 if sc_grid else 0.8
        vnf_player.choice_delay_offset_no_scroll = 91 if sc_grid else 0.8
        sc_start_observer()
    if sc_grid:
        # Keep the pacing owner enabled so the explicit choice claim has to
        # suppress it, including SDK6's unconditional periodic callback. The
        # delay leaves a stable native baseline before the CLI submits its act.
        $ vnf_player.nvl_auto_scroll_delay = 30
        jump sc_nvl_menu
    "Opening line."
    menu:
        "Choice 01":
            $ e3_mark("Choice 01")
        "Choice 02":
            $ e3_mark("Choice 02")
        "Choice 03":
            $ e3_mark("Choice 03")
        "Choice 04":
            $ e3_mark("Choice 04")
        "Choice 05":
            $ e3_mark("Choice 05")
        "Choice 06":
            $ e3_mark("Choice 06")
        "Choice 07":
            $ e3_mark("Choice 07")
        "Choice 08":
            $ e3_mark("Choice 08")
        "Choice 09":
            $ e3_mark("Choice 09")
        "Choice 10":
            $ e3_mark("Choice 10")
        "Choice 11":
            $ e3_mark("Choice 11")
        "Choice 12":
            $ e3_mark("Choice 12")
        "Choice 13":
            $ e3_mark("Choice 13")
        "Choice 14":
            $ e3_mark("Choice 14")
        "Choice 15":
            $ e3_mark("Choice 15")
        "Choice 16":
            $ e3_mark("Choice 16")
        "Choice 17":
            $ e3_mark("Choice 17")
        "Choice 18":
            $ e3_mark("Choice 18")
    sc_n "NVL line 1 with enough words to take some space on the screen."
    sc_n "NVL line 2 with enough words to take some space on the screen."
    sc_n "NVL line 3 with enough words to take some space on the screen."
    sc_n "NVL line 4 with enough words to take some space on the screen."
    sc_n "NVL line 5 with enough words to take some space on the screen."
    sc_n "NVL line 6 with enough words to take some space on the screen."
    sc_n "NVL line 7 with enough words to take some space on the screen."
    sc_n "NVL line 8 with enough words to take some space on the screen."
    sc_n "NVL line 9 with enough words to take some space on the screen."
    sc_n "NVL line 10 with enough words to take some space on the screen."
    sc_n "NVL line 11 with enough words to take some space on the screen."
    sc_n "NVL line 12 with enough words to take some space on the screen."
    sc_n "NVL line 13 final line at the bottom."
label sc_nvl_menu:
    $ e3_mark("nvl done")
    $ sc_phase += 1
    if sc_empty_focus:
        $ quick_menu = False
    $ sc_obs.clear()
    $ menu = nvl_menu
    menu:
        "NVL opt 01":
            $ e3_mark("NVL opt 01")
        "NVL opt 02":
            $ e3_mark("NVL opt 02")
        "NVL opt 03":
            $ e3_mark("NVL opt 03")
        "NVL opt 04":
            $ e3_mark("NVL opt 04")
        "NVL opt 05":
            $ e3_mark("NVL opt 05")
        "NVL opt 06":
            $ e3_mark("NVL opt 06")
        "NVL opt 07":
            $ e3_mark("NVL opt 07")
        "NVL opt 08":
            $ e3_mark("NVL opt 08")
        "NVL opt 09":
            $ e3_mark("NVL opt 09")
        "NVL opt 10":
            $ e3_mark("NVL opt 10")
        "NVL opt 11":
            $ e3_mark("NVL opt 11")
        "NVL opt 12":
            $ e3_mark("NVL opt 12")
        "NVL opt 13":
            $ e3_mark("NVL opt 13")
        "NVL opt 14":
            $ e3_mark("NVL opt 14")
    $ sc_stop_observer()
    $ menu = renpy.display_menu

    "Done line."
    return
