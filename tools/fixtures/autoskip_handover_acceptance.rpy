# Owned auto-skip handover acceptance fixture; engine checks use explicit raises under -O2.
init python:
    def _probe_f3_write():
        import json
        with open(_probe_f3_root + "/autoskip-publication.json", "w") as stream:
            json.dump(_probe_f3_box["report"], stream, indent=2)

    def _probe_f3_mark(name):
        import json
        path = _probe_f3_root + "/marks.json"
        try:
            with open(path) as stream:
                marks = json.load(stream)
        except IOError:
            marks = []
        marks.append(name)
        with open(path, "w") as stream:
            json.dump(marks, stream)

    def _probe_f3_stop_witness():
        box = globals().get("_probe_f3_box")
        if box is not None:
            box["witness_active"] = False
        # The engine may be iterating the old list. Do not skip the following
        # unrelated callback when this witness retires during that dispatch.
        config.periodic_callbacks = [callback for callback in config.periodic_callbacks
                                     if callback is not _probe_f3_periodic]

    def _probe_f3_start_witness():
        _probe_f3_stop_witness()
        _probe_f3_box["next_tick"] = _vnf_time_monotonic() + .1
        _probe_f3_box["witness_active"] = True
        config.periodic_callbacks.append(_probe_f3_periodic)

    def _probe_f3_periodic():
        import os
        if not _probe_f3_box.get("witness_active"):
            return
        try:
            # The runner writes this only after its final capture, on success
            # or failure. Keep witnessing late events until that boundary.
            if os.path.isfile(_probe_f3_root + "/autoskip-handover-acceptance.json"):
                _probe_f3_stop_witness()
                return
            now = _vnf_time_monotonic()
            if now < _probe_f3_box["next_tick"]:
                return
            _probe_f3_box["next_tick"] += .1
            if _probe_f3_box["next_tick"] < now:
                _probe_f3_box["next_tick"] = now + .1
            _probe_f3_tick()
        except BaseException:
            _probe_f3_stop_witness()
            raise

    def _probe_f3_discovery(explicit_list=None, strict=False):
        if strict and _probe_f3_box.get("unavailable"):
            raise RuntimeError("owned F3 discovery-unavailable injection")
        return _probe_f3_box["original_discovery"](explicit_list, strict=strict)

    def _probe_f3_transform(rows):
        _probe_f3_box["report"]["transform_calls"] += 1
        return rows

    def _probe_f3_event(event):
        kind = event.get("type")
        if kind not in ("game_state", "screen_content", "auto_skipped", "choice_request", "choice_resolved", "choice_withdrawn"):
            return
        row = _VNF_NATIVE_DICT_TYPE(type=kind, elapsed=_vnf_time_monotonic() - _probe_f3_box["start"])
        for key in ("_auto_advancing", "choices", "full_items", "interactions", "modal_overlay_screens",
                    "request_id", "logical_request_id", "id", "resolved_by", "success", "reason"):
            if key in event:
                row[key] = event[key]
        events = _probe_f3_box["report"]["events"]
        if len(events) < 120:
            events.append(row)
        if kind in ("choice_resolved", "choice_withdrawn", "auto_skipped"):
            critical = _probe_f3_box["report"]["critical_events"]
            if len(critical) >= 32:
                raise RuntimeError("F3 native acceptance: unexpected critical-event overflow")
            critical.append(row)

    def _probe_f3_setup(mode, acceptance=False):
        global _probe_f3_box, _vnf_get_showing_screens
        _vnf_set_config_key("auto_advance", False)
        _vnf_set_config_key("fast_forward", False)
        vnf_player.auto_skip_single_choice = True
        vnf_player.allow_user_override = True
        vnf_player.post_action_delay = 4.0
        vnf_player.choice_highlight_delay = 0.0
        vnf_player.pacing = "off"
        vnf_player.adaptive_scrape = False
        vnf_player.scrape_visible_list = None
        _probe_f3_box = _VNF_NATIVE_DICT_TYPE(start=_vnf_time_monotonic(), mode=mode, acceptance=acceptance,
            unavailable=mode == "unknown_at_arm", recovered=False,
            original_discovery=_vnf_get_showing_screens,
            report=_VNF_NATIVE_DICT_TYPE(mode=mode, engine=renpy.version_string,
                transform_calls=0, branch_count=0, snapshots=_VNF_NATIVE_LIST_TYPE(),
                events=_VNF_NATIVE_LIST_TYPE(), critical_events=_VNF_NATIVE_LIST_TYPE()))
        _vnf_get_showing_screens = _probe_f3_discovery
        _vnf_add_screen_transform(_probe_f3_transform, priority=99)
        _vnf_add_event_hook(_probe_f3_event)
        _probe_f3_write()
        # An observer must not become a timed answer that blocks autoskip.
        _probe_f3_start_witness()

    def _probe_f3_tick():
        import os
        elapsed = _vnf_time_monotonic() - _probe_f3_box["start"]
        if _probe_f3_box["mode"] == "modal_late" and elapsed >= 0.4 and not _probe_f3_box.get("shown"):
            _probe_f3_box["shown"] = True
            renpy.show_screen("probe_f3_modal")
            renpy.restart_interaction()
        recovery = _probe_f3_root + "/f3-recover"
        if os.path.exists(recovery):
            os.unlink(recovery)
            _probe_f3_box["unavailable"] = False
            _probe_f3_box["recovered"] = True
            renpy.hide_screen("probe_f3_modal")
            renpy.restart_interaction()
        # Record actual engine screen properties without suppressing strict
        # discovery failure in production. This observer uses the saved helper.
        native_screens = _VNF_NATIVE_LIST_TYPE()
        for tag, screen in _probe_f3_box["original_discovery"](strict=True):
            canonical = renpy.get_screen(tag)
            native_screens.append(_VNF_NATIVE_DICT_TYPE(tag=tag,
                discovered_modal=bool(getattr(screen, "modal", False)),
                canonical_modal=bool(getattr(canonical, "modal", False))))
        for tag in ("choice", "nvl", "nvl_choice"):
            canonical = renpy.get_screen(tag)
            if canonical is not None and not any(row["tag"] == tag for row in native_screens):
                native_screens.append(_VNF_NATIVE_DICT_TYPE(tag=tag, omitted_by_dynamic_discovery=True,
                    canonical_modal=bool(getattr(canonical, "modal", False))))
        # Normal shim callbacks perform all scraping/publication. The witness
        # does not add force scrapes or transforms, so the counter is meaningful.
        snapshots = _probe_f3_box["report"]["snapshots"]
        current = _VNF_NATIVE_DICT_TYPE(elapsed=elapsed,
                armed=_vnf_autoskip.resolve_value is not None,
                owner=_vnf_autoskip.resolve_owner, active_owner=_vnf_runtime.active_menu_serial,
                depth=len(renpy.game.contexts), armed_depth=_vnf_autoskip.resolve_depth,
                menu_context_present=_vnf_current_menu_context[0] is not None,
                request_id=_vnf_request.request_id,
                logical_request_id=(_vnf_current_menu_context[0] or {}).get("logical_request_id"),
                pause_reasons=_VNF_NATIVE_LIST_TYPE(_vnf_autoskip.pause_reasons),
                screens=native_screens, unavailable=_probe_f3_box["unavailable"],
                recovered=_probe_f3_box["recovered"],
                transform_calls=_probe_f3_box["report"]["transform_calls"])
        _probe_f3_box["report"]["current"] = current
        if len(snapshots) < 100:
            snapshots.append(current)
        if (_probe_f3_box["acceptance"] and elapsed >= 5.5
                and not _probe_f3_box["recovered"]
                and _probe_f3_box["mode"] in ("modal_at_arm", "modal_late", "unknown_at_arm")):
            problem = None
            if current["armed"] or not current["request_id"] or not current["menu_context_present"]:
                problem = "blocked menu did not hand over to a real request"
            if _probe_f3_box["report"]["branch_count"]:
                problem = "branch executed while blocked"
            if any(row["type"] == "auto_skipped" for row in _probe_f3_box["report"]["critical_events"]):
                problem = "blocked menu falsely reported automatic completion"
            if problem:
                _probe_f3_box["report"]["failure"] = problem
                _probe_f3_write()
                raise RuntimeError("F3 native acceptance: " + problem)
        _probe_f3_write()

screen probe_f3_modal():
    modal True
    zorder 200
    frame:
        xalign .5
        yalign .3
        text "Owned modal witness: automation must hold."

screen probe_f3_nonmodal():
    zorder 200
    text "Owned passive visual control." xalign .5 yalign .2

label idiom_f3_MODE:
    $ _probe_f3_setup("MODE")
    if "MODE" == "modal_at_arm":
        show screen probe_f3_modal
    if "MODE" == "nonmodal":
        show screen probe_f3_nonmodal
    if "MODE" == "nvl":
        $ menu = nvl_menu
    menu:
        "Owned Continue":
            $ _probe_f3_box["report"]["branch_count"] += 1
            $ _probe_f3_box["report"]["branch_elapsed"] = _vnf_time_monotonic() - _probe_f3_box["start"]
            $ _probe_f3_mark("f3:branch")
    $ _probe_f3_mark("f3:menu_returned")
    "Owned witness after menu."
    jump probe_end
