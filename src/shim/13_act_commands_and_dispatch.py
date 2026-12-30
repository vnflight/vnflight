# -*- coding: utf-8 -*-

def _vnf_resolve_act_interaction(cmd_args):
    """Resolve an explicit identity or use the shared display-label policy."""
    rows = _vnf_runtime._vnf_current_interactions
    if "id" in cmd_args:
        matches = [row for row in rows if row.get("id") == cmd_args["id"]]
        return ((matches[0], None) if len(matches) == 1 else (None, matches or None))
    if cmd_args.get("index") is not None:
        try:
            index = int(cmd_args["index"])
        except (ValueError, TypeError):
            return None, None
        matches = [row for row in rows if row.get("index") == index]
        return ((matches[0], None) if len(matches) == 1 else (None, matches or None))
    matched, ambiguous, exact = _vnf_match_control_label(cmd_args.get("label"), rows)
    return matched, ambiguous


def _vnf_already_selected_menu(action):
    """Only reject a pure ShowMenu no-op, never a selected toggle.

    ShowMenu's selected flag means only that its screen is showing. With
    arguments (ShowMenu("notebook", tab="map") on the journal tab) the
    engine re-shows that screen with them, a real tab or page change,
    so only an argument-free ShowMenu counts as already open.
    """
    if _vnf_is_sequence(action):
        if len(action) != 1:
            return False
        action = action[0]
    try:
        return (action.__class__.__name__ == "ShowMenu"
            and not getattr(action, "args", None)
            and not getattr(action, "kwargs", None)
            and bool(action.get_selected()))
    except Exception:
        return False

def _vnf_act_decision_is_current(decision, interaction):
    if not decision:
        return True
    if (decision.get('interaction_owner') is not None
            and decision['interaction_owner'] != _vnf_context_token()):
        return False
    if (decision.get('shim_instance') is not None
            and decision['shim_instance'] != _vnf_client._source_id):
        return False
    if (decision.get('timeline_serial') is not None
            and decision['timeline_serial'] != _vnf_runtime.timeline_serial):
        return False
    # A screen control belongs to the current screen, not the suspended
    # story menu beneath it (notably the engine's exception controls).
    # Choice resolution additionally owns the active request/value map.
    if interaction and (interaction.get('source') == 'choice'
                        or (not interaction.get('source') and interaction.get('type') == 'choice')):
        menu = _vnf_current_menu_context[0] or {}
        return decision.get('request_id') == (menu.get('logical_request_id') or menu.get('reissue_root_request_id')
                                              or menu.get('req_id') or _vnf_request.request_id)
    return True

def _vnf_cmd_drag(cmd_args):
    source_id, target_id = cmd_args.get("id"), cmd_args.get("target_id")
    # Interaction IDs address the published rows/private ownership refs.
    # Input control IDs are a separate frozen protocol identity, carried in
    # the bridge-validated endpoint fingerprints even if the rows vanish.
    proofs = [cmd_args.get("expected_interaction"), cmd_args.get("expected_target_interaction")]
    captured_ids = []
    for proof in proofs:
        value = proof.get("control_id") if _vnf_is_mapping(proof) else None
        value = _vnf_text(value) if _vnf_bi_any(_vnf_bi_type(value) is kind for kind in (str, bytes, _vnf_bi_type(u""))) else None
        captured_ids.append(value if value is not None and value.startswith("input:") and len(value) > 6 else None)
    source_control_id, target_control_id = captured_ids
    def refused(reason, message):
        result = dict(success=False, operation="drag", interaction_type="drag", resolved_as="input",
            outcome="refused", drag_phase="cancelled", execution_pending=False,
            execution_applied=False, input_started=False, press_delivered=False,
            release_delivered=False, movement_observed=False, gesture_completed=False,
            retry_safe=True, cleanup_status="not_needed", reason=reason, error=message)
        # Malformed/unadmitted commands have no trustworthy endpoint IDs.
        # Omit them rather than poisoning receipt delivery with invalid IDs.
        if source_control_id is not None: result["source_control_id"] = source_control_id
        if target_control_id is not None: result["target_control_id"] = target_control_id
        return result
    if None in captured_ids or source_control_id == target_control_id:
        return refused("invalid_drag_target", "Drag requires two distinct frozen input control identities.")
    if _vnf_native_pending() or _vnf_preresolve.steps:
        return refused("action_in_flight", "A native operation is pending. Wait for its result.")
    if source_id == target_id:
        return refused("invalid_drag_target", "Choose two different drag endpoints from current state.")
    endpoints = []
    for control_id, field, role in ((source_id, "expected_interaction", "drag_source"),
                                   (target_id, "expected_target_interaction", "drop_target")):
        expected = cmd_args.get(field)
        row = _vnf_bi_next((r for r in _vnf_runtime._vnf_current_interactions if r["id"] == control_id), None)
        if (row is None or row.get("type") != "drag" or row.get("source") != "input"
                or not expected or row.get("control_id") != expected.get("control_id")
                or role not in row.get("operations", ())
                or row.get("disabled")):
            return refused("drag_endpoint_unavailable", "The selected drag endpoint is unavailable. Read state again.")
        if not _vnf_act_decision_is_current(cmd_args.get("decision"), row):
            return refused("timeline_superseded", "The decision changed. Read state again.")
        if not expected or _vnf_bi_any(row.get(key) != value for key, value in expected.items()):
            return refused("stale_interaction", "A drag endpoint changed. Read state again.")
        ref = _vnf_runtime._vnf_interaction_raw_refs.get(control_id)
        binding = (_vnf_runtime.action_binding_rows or {}).get(control_id)
        if (not ref or len(ref) < 5 or not binding or binding[0] != row.get("binding_revision")
                or binding[1] != _vnf_runtime.timeline_serial or binding[2] is not ref[4]
                or len(ref[4]) != 15 or ref[4][14][0] != "drag"):
            return refused("binding_unproven", "The endpoint has no current native ownership proof.")
        facts, reason = _vnf_drag_live(ref[4], rendered=False)
        if reason is not None:
            return refused(reason, "The drag endpoint is not currently available. Nothing was dragged.")
        endpoints.append((row, ref[4], facts))
    source_row, source_locator, source_facts = endpoints[0]
    target_row, target_locator, target_facts = endpoints[1]
    if (source_facts["group"] is not target_facts["group"]
            or source_facts["owner"] is not target_facts["owner"]):
        return refused("drag_group_mismatch", "Both endpoints must belong to the same native drag group.")
    mouse, pg = _vnf_runtime.drag_mouse, _vnf_runtime.drag_pygame
    if mouse.mouse_pos is not None or _vnf_bi_any(mouse.mouse_buttons) or renpy.display.focus.get_grab() is not None:
        return refused("pointer_owned", "The native pointer is already owned by another interaction.")
    source, target = source_facts["widget"], target_facts["widget"]
    token = _VNF_NATIVE_OBJECT_TYPE()
    operation = _VNF_NATIVE_DICT_TYPE(nonce=cmd_args.get("nonce"),
        instance_id=cmd_args.get("instance_id"), reset_generation=cmd_args.get("reset_generation"),
        source_control_id=source_control_id, target_control_id=target_control_id,
        source=source, target=target, group=source_facts["group"],
        source_locator=source_locator, target_locator=target_locator,
        source_facts=source_facts, target_facts=target_facts,
        context=renpy.game.context(), timeline=_vnf_runtime.timeline_serial,
        enabled_token=_vnf_runtime.poll_enabled_token, client=_vnf_client,
        token=token, active=True, terminal=False, pending=None, phases=None, phase_index=0,
        input_started=False, pressed=False, moved=False, released=False, dispatching=False,
        phase="admitted", callbacks=_VNF_NATIVE_LIST_TYPE(), callback_status="complete",
        computed_target_status="unavailable", initial_position=(source.x, source.y),
        original_pointer=mouse.mouse_pos, original_buttons=_VNF_NATIVE_LIST_TYPE(mouse.mouse_buttons),
        claim_owner=("drag", token), deadline=_vnf_time_monotonic() + 12.0,
        event_was_blocked=bool(pg.event.get_blocked(_vnf_runtime.drag_event_type)),
        event_was_member=_vnf_runtime.drag_event_type in renpy.display.core.ALL_EVENTS,
        control_ids=_VNF_NATIVE_LIST_TYPE())
    for row in _vnf_runtime._vnf_current_interactions:
        if row.get("type") != "drag": continue
        ref = _vnf_runtime._vnf_interaction_raw_refs.get(row["id"])
        if ref and len(ref) >= 5 and ref[4] and len(ref[4]) == 15 and ref[4][14][0] == "drag":
            if ref[4][14][4]["group"] is source_facts["group"]:
                operation["control_ids"].append((ref[0], row["control_id"]))
    # Predicates run inside native group lookup, not through behavior.run.
    # Until a separate audited observer covers them, report partial visibility.
    default_predicate = getattr(renpy.display.dragdrop, "default_drop_allowable", None)
    if _vnf_bi_any(member[2][6] is not default_predicate for member in source_facts["members"]):
        operation["callback_status"] = "truncated"
    _vnf_runtime.drag_operation = operation
    _vnf_note_prompt_action()
    try:
        _vnf_claim_mouse_events(operation["claim_owner"], ("MOUSEMOTION", "MOUSEBUTTONDOWN", "MOUSEBUTTONUP"))
        if not _vnf_bi_all(pg.event.get_blocked(kind) for kind in _vnf_runtime.drag_pointer_types):
            _vnf_drag_finish(operation, "pointer_claim_unavailable", retained=True)
            return None
        pg.event.set_allowed(_vnf_runtime.drag_event_type)
        renpy.display.core.ALL_EVENTS.add(_vnf_runtime.drag_event_type)
        _vnf_drag_progress(operation, "admitted")
        renpy.redraw(source, 0)
    except Exception:
        _vnf_drag_finish(operation, "drag_prepare_failed", retained=True)
    return None

def _vnf_cmd_adjust(cmd_args):
    if _vnf_native_pending("command", "observation", "back", "click", "queued") or _vnf_preresolve.steps:
        return _vnf_refusal(reason="action_in_flight", operation="adjust",
            error="A native action is pending. Wait for its result.")
    value = cmd_args.get("value")
    if not _vnf_slider_number(value):
        return _vnf_refusal(reason="invalid_adjustment", operation="adjust",
            error="The position must be a finite number, not a boolean.")
    row, ambiguous = _vnf_resolve_act_interaction(cmd_args)
    if ambiguous or row is None:
        return _vnf_refusal(reason="control_unavailable", operation="adjust",
            error="Choose an unambiguous numbered slider from current state.")
    if row.get("type") != "bar" or row.get("operations") != ["adjust"] or row.get("disabled"):
        return _vnf_refusal(reason="operation_unavailable", operation="adjust",
            error="This control is not an adjustable gameplay slider.")
    if not _vnf_act_decision_is_current(cmd_args.get("decision"), row):
        return _vnf_refusal(reason="timeline_superseded", operation="adjust",
            error="The decision changed. Read state again.")
    expected = cmd_args.get("expected_interaction")
    if expected and _vnf_bi_any(row.get(key) != val for key, val in expected.items()):
        return _vnf_refusal(reason="stale_interaction", operation="adjust",
            error="The slider changed. Read state again.")
    ref = _vnf_runtime._vnf_interaction_raw_refs.get(row["id"])
    binding = (_vnf_runtime.action_binding_rows or {}).get(row["id"])
    if (not ref or len(ref) < 5 or not binding or binding[0] != row.get("binding_revision")
            or binding[1] != _vnf_runtime.timeline_serial or binding[2] is not ref[4]
            or len(ref[4]) != 15 or ref[4][14][0] != "bar"):
        return _vnf_refusal(reason="binding_unproven", operation="adjust",
            error="The slider has no current destination proof. Read state again.")
    locator = ref[4]
    widget, owner, reason = _vnf_slider_live(locator)
    if reason:
        # The live check's code is diagnostic only (the host promotes no
        # such field); the refusal is a literal table reason.
        _vnf_log(u"Adjust refused: slider unavailable ({})".format(reason))
        return _vnf_refusal(reason="control_unavailable", operation="adjust",
            error="The slider is not currently available. Nothing was adjusted.")
    if row["integer_range"] and int(value) != value:
        return _vnf_refusal(reason="invalid_adjustment", operation="adjust",
            error="This slider requires a whole-number position.")
    metadata = _VNF_NATIVE_DICT_TYPE(operation="adjust", control_id=row["control_id"],
        units="adjustment_position", requested_value=value, readback_status="pending")
    def release():
        # The executor just revalidated this locator in the same main-thread
        # turn and entered its owning screen scope. Resolve once more before
        # any mutation, never invoke a stored/replaced adjustment.
        current, current_owner, error = _vnf_slider_live(locator)
        if error:
            raise RuntimeError("Slider changed before release: " + error)
        return _vnf_slider_release(current, current_owner, value, metadata)
    _vnf_queue_native_click(release, row["display_label"], row["screen"],
        nonce=cmd_args.get("nonce"), native_locator=locator, adjustment=metadata)
    receipt = _vnf_receipt(command="act", success=True, execution_pending=True,
        resolved_as="button", interaction_type="adjust", wait_after_action=False,
        story_entry=False, label=row["display_label"], screen=row["screen"])
    receipt.update(metadata)
    _vnf_client.push_event(receipt)
    return None

def _vnf_act_row_refusal(row):
    """The refusal for a matched row act never clicks, or None."""
    if _vnf_control_label_is_prompt(row):
        # A menu's prompt text sits among its rows but is not a choice.
        return _vnf_refusal(reason="menu_caption",
            error=u"'{}' is the menu's prompt, not a choice.".format(row.get("display_label", "")))
    if row.get("disabled"):
        # Matched but greyed out. Say so instead of attempting the
        # action, which used to end in a silent "(no new events)"
        # (Sleep in daytime, Wait from the wrong scene, etc.).
        return _vnf_refusal(reason="interaction_disabled",
            error=u"'{}' is disabled and cannot be clicked right now.".format(row.get("display_label", "")))
    return None

def _vnf_act_admission(cmd_args):
    """Resolve the act target: (row, None, False) or (None, refusal, pushed).

    One admission for the first resolve and for the re-resolve after a
    deferred menu activation: decision binding, expected interaction,
    ambiguity, no match, the row's own refusal, and sliders/drags that
    need their operation. pushed: the act handler pushes this refusal
    itself rather than returning it (one receipt either way).
    """
    row, ambiguous = _vnf_resolve_act_interaction(cmd_args)
    if not _vnf_act_decision_is_current(cmd_args.get("decision"), row):
        return None, _vnf_refusal(reason="timeline_superseded",
            error="The decision changed before execution. Read state again."), False
    expected = cmd_args.get("expected_interaction")
    if expected and (not row or _vnf_bi_any(
            row.get(key) != value for key, value in expected.items())):
        return None, _vnf_refusal(reason="stale_interaction",
            error="The selected control changed before execution. Read state and choose again."), False
    if ambiguous:
        # Fail closed: never click when the target reached more than
        # one interaction.  Name every candidate so the caller can
        # retry unambiguously by number or exact label.
        described = ", ".join(_vnf_act_candidate_desc(itr) for itr in ambiguous)
        searched = cmd_args.get("label", cmd_args.get("id", ""))
        return None, _vnf_refusal(reason="ambiguous_interaction",
            error=_vnf_guidance(u"'{}' matches more than one thing: {} - <act()> by "
                                u"number or exact label.", searched, described)), True
    if row is None:
        available = [itr["display_label"] for itr in _vnf_runtime._vnf_current_interactions]
        candidates = []
        if cmd_args.get("id"):
            candidates.append(cmd_args["id"])
        if cmd_args.get("label") and cmd_args.get("label") not in candidates:
            candidates.append(cmd_args["label"])
        searched = candidates if candidates else [cmd_args.get("index")]
        return None, _vnf_refusal(reason="no_matching_interaction",
            error=u"No interaction matching {}. Available: {}".format(
                _vnf_label_list(searched), _vnf_label_list(available) if available
                else "none; read state or wait for a current interaction")), True
    refusal = _vnf_act_row_refusal(row)
    if refusal is not None:
        return None, refusal, True
    if row.get("type") == "bar":
        return None, _vnf_refusal(reason="operation_required",
            error=_vnf_guidance(u"<Use adjust()> for this slider.")), False
    if row.get("type") == "drag":
        return None, _vnf_refusal(reason="operation_required",
            error=_vnf_guidance(u"<Use drag()> for drag controls.")), False
    return row, None, False

def _vnf_cmd_act(cmd_name, cmd_args):
    if cmd_args.get("operation") == "drag":
        return _vnf_cmd_drag(cmd_args)
    if cmd_args.get("operation") == "adjust":
        return _vnf_cmd_adjust(cmd_args)
    if cmd_args.get("operation") not in (None, "act"):
        return _vnf_refusal(reason="unsupported_operation", error="Unknown control operation.")
    if _vnf_native_pending("command", "observation", "back", "click", "queued"):
        return _vnf_refusal(reason="action_in_flight",
            error="A native command is still pending; wait for its result.")
    if _vnf_preresolve.steps:
        # Step buttons may already have side effects. Keep the existing
        # target and nonce together until the sequence finishes.
        return _vnf_refusal(reason="action_in_flight",
            error="A previous act is executing pre-resolve steps. Wait for it to finish.")
    # ---- Resolve an interaction by ID, label, or index ----
    # Uses the cached canonical interaction list.
    _itr_matched, _refusal, _pushed = _vnf_act_admission(cmd_args)
    if _pushed:
        _vnf_client.push_event(_vnf_receipt(command="act", **_refusal))
        return
    if _refusal is not None:
        return _refusal
    if _itr_matched["source"] == "choice":
        if not _vnf_menu_is_current():
            _vnf_suspend_foreign_menu()
            return _vnf_refusal(reason="menu_not_current",
                error="The menu is not current. Nothing was selected; read state again.")
        # Resolve as a menu choice via the existing mechanism.
        _ci = _itr_matched.get("choice_index")
        if _ci is not None and not (
                _vnf_request.request_id and _vnf_request.value_map):
            # The choice_request for this exact menu can already be
            # on the wire (the client/agent sees it) while local
            # activation is still deferred for user-pacing (see
            # _compute_pacing_delay) -- the menu renders and pushes
            # its choice_request immediately, but _vnf_request only
            # gets armed once the pacing deadline elapses via the
            # periodic callback. An act() landing in that window
            # used to fall straight to "No active choice request"
            # below and rely on the caller's resync+retry recovery
            # to fix it -- two extra bridge round trips for a menu
            # that never actually changed (resync's own "Restored
            # local choice state" outcome, the only path it ever
            # takes here, proves it's always this exact case, not a
            # genuine new/changed menu). Since an act() has already
            # arrived, there is no more user-pacing benefit to
            # withholding activation, so settle any one-shot
            # visibility filter and fire the deferred activation now
            # instead of bouncing through a separate resync command.
            if _vnf_pending_vis_check[0] is not None:
                _vnf_periodic_vis_check()
            _dc = _vnf_deferred_choice[0]
            if _dc is not None:
                _vnf_deferred_choice[0] = None
                _dc[1]()
                # Re-resolve against the now-current interaction
                # cache: the vis-check settle above (or the
                # activation itself) may have re-numbered choices,
                # so admit _itr_matched/_ci exactly as a fresh retry
                # would rather than trust the pre-activation snapshot.
                _itr_matched, _refusal, _pushed = _vnf_act_admission(cmd_args)
                if _refusal is not None:
                    return _refusal
                if _itr_matched.get("source") != "choice":
                    # The agent chose a choice; a button it never saw now
                    # matches (label acts carry no expected row). Refuse
                    # as the main path does for a changed control.
                    return _vnf_refusal(reason="stale_interaction",
                        error="The selected control changed before execution. Read state and choose again.")
                _ci = _itr_matched.get("choice_index")
        if _ci is not None and _vnf_request.request_id and _vnf_request.value_map:
            if _ci in _vnf_request.value_map:
                _new_nonce = cmd_args.get("nonce")
                _old_nonce = getattr(_vnf_request, "action_nonce", None)
                if _old_nonce and _old_nonce != _new_nonce:
                    _vnf_report_pending_choice(
                        False, "A newer act replaced this act before it executed.",
                        reason="timeline_superseded", refused=True)
                _vnf_request.action_nonce = _new_nonce
                try:
                    _vnf_stop_request_acquisition()
                    _max_obs_duration = _vnf_begin_observation(_ci)
                except BaseException:
                    # The handler's failure receipt stays the outcome; no
                    # armed observation may select it later.
                    _vnf_request.action_nonce = None
                    _vnf_request.obs_target = None
                    _vnf_request.obs_start = None
                    raise
                _vnf_client.push_event(dict(
                    type="observation_started",
                    command="act",
                    delay=0.0,
                    max_duration=_max_obs_duration,
                ))
                _vnf_client.push_event(_vnf_receipt(command="act",
                    success=True, execution_pending=True,
                    resolved_as="choice",
                    label=_itr_matched["display_label"],
                    index=_ci))
                # Queueing observation is not native execution. The
                # executor sets the flag only when it performs the action.
            else:
                _vnf_client.push_event(_vnf_receipt(command="act", **_vnf_refusal(reason="choice_unmapped",
                    error=u"Choice index {} not in value_map".format(_ci))))
        else:
            _vnf_client.push_event(_vnf_receipt(command="act", **_vnf_refusal(reason="no_active_choice_request",
                error="No active choice request for choice resolution")))
    else:
        return _vnf_cmd_act_button(_itr_matched, cmd_args)

def _vnf_cmd_act_button(_itr_matched, cmd_args, screen_option=None):
    """Click an admitted button row through its proven native binding."""
    # Resolve as a screen-button action using cached raw ref.
    _itr_id = _itr_matched["id"]
    _raw = _vnf_runtime._vnf_interaction_raw_refs.get(_itr_id)
    _revision = _itr_matched.get("binding_revision")
    _binding = (_vnf_runtime.action_binding_rows or {}).get(_itr_id)
    if (_vnf_bi_type(_revision) not in (_vnf_bi_type(0), _vnf_bi_type(1 << 64)) or _revision <= 0
            or not _vnf_is_sequence(_raw) or len(_raw) < 5
            or not _vnf_is_sequence(_raw[4]) or len(_raw[4]) < 14
            or not _vnf_is_sequence(_binding) or len(_binding) < 3 or _binding[0] != _revision
            or _binding[1] != _vnf_runtime.timeline_serial
            or _binding[2] is not _raw[4]):
        # A new screen walk proves only what exists now, not what the
        # published control selected. Providers must preserve its ref.
        return _vnf_refusal(reason="binding_unproven",
            binding_counts=_vnf_count_binding_outcome(reason="binding_unproven"),
            error="The action was not executed. Re-read state before another action; if this repeats, this control needs binding support.")
    if _raw:
        _disp, action_obj, matched_label, matched_screen = _raw[:4]
        _native_locator = _raw[4]
        _masked_form = len(_raw) > 5 and _raw[5]
        if _vnf_already_selected_menu(action_obj):
            return _vnf_refusal(reason="already_selected",
                error="That menu is already open. Choose another button.")
        if screen_option is not None:
            _vnf_queue_native_click(action_obj, matched_label, matched_screen,
                native_locator=_native_locator, screen_option=screen_option,
                option_label=_itr_matched["display_label"])
            return
        _vnf_log(u"Interact: clicking button {!r} on {!r}".format(
            matched_label, matched_screen))
        _vnf_client.push_event(_vnf_receipt(command="act",
            success=True, execution_pending=True,
            resolved_as="button",
            interaction_type=_itr_matched.get("type", "other"),
            wait_after_action=_itr_matched.get("wait_after_action"),
            story_entry=_itr_matched.get("story_entry"),
            label=_itr_matched["display_label"],
            screen=matched_screen))
        _use_button_observation = (
            _itr_matched.get("type") != "key"
            and not (_native_locator is not None and len(_native_locator) == 15 and _native_locator[14]
                     and _native_locator[14][0] == "native_dismiss")
            and vnf_player.observation_delay_clicks
            and vnf_player.allow_user_override
            and not getattr(renpy.store, "main_menu", False)
            and matched_screen not in ("menu", "main_menu")
        )
        # Decision evidence for rewind(to="choice"), read now from the row
        # accepted; optional bookkeeping that never blocks the click.
        _decision = globals().get("_vnf_row_records_choice")
        _decision = bool(_vnf_engine_entry(_decision, _itr_matched)) if _decision is not None else False
        if _use_button_observation:
            # Start button observation: highlight, delay, then fire.
            _vnf_runtime._vnf_button_observation_target = (
                _disp, action_obj, matched_label, matched_screen,
                _vnf_navigation_nonce(_itr_matched, cmd_args.get("nonce")), cmd_args.get("nonce"), _native_locator,
                _vnf_context_token(),  # The click runs in the context it was admitted in.
                _decision, _masked_form)
            try:
                _vnf_runtime._vnf_button_observation_focus_applied = _vnf_show_button_outline(
                    _disp, matched_label, matched_screen)
                _vnf_runtime._vnf_button_observation_start = _vnf_clock()
                _btn_obs_delay = _vnf_button_observation_delay(matched_label)
            except BaseException:
                # The handler's failure receipt must stay the outcome:
                # never let the armed observation click afterwards.
                _vnf_runtime._vnf_button_observation_target = None
                raise
            _vnf_client.push_event(dict(
                type="observation_started",
                delay=_btn_obs_delay))
            _vnf_log(u"Button observation started for {!r}".format(matched_label))
        else:
            _vnf_queue_native_click(action_obj, matched_label, matched_screen,
                nonce=cmd_args.get("nonce"),
                native_locator=_native_locator, masked_form=_masked_form,
                navigation_nonce=_vnf_navigation_nonce(_itr_matched, cmd_args.get("nonce")),
                **({"records_choice": True} if _decision else {}))

def _vnf_cmd_screenshot(cmd_name, cmd_args):
    hide_gui = cmd_args.get("hide_gui", True)
    size = cmd_args.get("size", None)
    if size is not None:
        size = _vnf_validate_setting("screenshot_size", size)
    _vnf_log("Manual screenshot requested (hide_gui={})".format(hide_gui))
    captured = _vnf_capture_screenshot(size=size, hide_gui=hide_gui,
        force=True, capture_id=cmd_args.get("capture_id"),
        **({"marks": cmd_args["marks"]} if cmd_args.get("marks") else {}))
    if not captured:
        return dict(success=False, reason="observation_unavailable",
                    error="Screenshot capture unavailable")
    return dict(success=True, error=None)

def _vnf_modify_receipt(command, result):
    """The receipt for a debug writer's result (inventory/stats modify).

    A writer that refused before writing returns _vnf_refusal: nothing ran.
    Any other failure may have applied part of the changes first.
    """
    if not _vnf_is_mapping(result):
        result = {}
    if (result.get("success") is False and result.get("execution_applied") is False
            and result.get("reason")):
        return _vnf_receipt(command=command, **dict(result, message=result.get("error") or u""))
    receipt = _vnf_receipt(command=command,
        success=bool(result.get("success", False)),
        message=result.get("message", ""),
    )
    if not receipt["success"]:
        # The adapter's own wording stays in message.
        receipt.update(reason="command_failed", mutation_may_have_applied=True, retry_safe=False)
    return receipt

def _vnf_cmd_inventory_modify(cmd_name, cmd_args):
    changes = cmd_args.get("changes", [])
    if not changes:
        _vnf_client.push_event(_vnf_receipt(command="inventory_modify", **_vnf_refusal(
            reason="invalid_arguments", error="No changes provided")))
    else:
        receipt = _vnf_modify_receipt("inventory_modify", _vnf_apply_inventory_changes(changes))
        _vnf_log(u"Inventory modify: {}".format(receipt.get("message", "")))
        _vnf_client.push_event(receipt)

def _vnf_cmd_stats_modify(cmd_name, cmd_args):
    changes = cmd_args.get("changes", {})
    if not changes:
        _vnf_client.push_event(_vnf_receipt(command="stats_modify", **_vnf_refusal(
            reason="invalid_arguments", error="No changes provided")))
    else:
        receipt = _vnf_modify_receipt("stats_modify", _vnf_apply_stats_changes(changes))
        _vnf_log(u"Stats modify: {}".format(receipt.get("message", "")))
        _vnf_client.push_event(receipt)

def _vnf_cmd_back(cmd_name, cmd_args):
    _vnf_command_phase("checking")
    # Never send Return into ordinary story. Legacy overlays_only is
    # accepted but no longer changes this safety rule.
    # Close the topmost overlay or game-menu screen.
    # For Show()-based overlays (shop, rest, wait), use Hide().
    # For ShowMenu()-based screens, use Return() (Escape).
    owner = _vnf_interaction_owner()
    if owner.get("error_screen"):
        _vnf_client.push_event(_vnf_receipt(command="back", **_vnf_refusal(
            reason="exception_screen",
            error=_vnf_guidance(
                  u"The game is showing an exception screen. <Read state()> "
                  u"and <use act()> on a visible recovery control, such as "
                  u"Ignore or Rollback. The <back()> command cannot dismiss "
                  u"this screen."))))
        return
    if owner.get("ambiguous_menu"):
        _vnf_client.push_event(_vnf_receipt(command="back", **_vnf_refusal(
            reason="confirmation_pending",
            error=_vnf_guidance(
                  u"This menu may be asking for confirmation. <Read state()> and "
                  u"<use act()> on a visible control. Nothing was closed."))))
        return
    if owner.get("confirmation_screen"):
        _vnf_client.push_event(_vnf_receipt(command="back", **_vnf_refusal(
            reason="confirmation_pending",
            error=_vnf_guidance(
                  u"A confirmation prompt is active. <Read state()> and "
                  u"<use act()> on its visible answer or cancel control. "
                  u"Nothing was closed."))))
        return
    _back_target = owner["overlay"]
    _back_layer = owner.get("overlay_layer")
    _modal = owner["modal"]
    _called_screen = owner["called_screen"]
    _generic_game_menu = owner["game_menu"]
    # A modal Show-based panel can cover a non-modal call screen.
    # Hide only that registered panel, never its waiting caller.
    _covered_overlay = False
    if (_called_screen and _modal and _modal != _called_screen
            and _modal in _vnf_overlay_screens
            and _modal not in _vnf_passive_overlay_screens):
        try:
            _panel = _vnf_back_target_screen(_modal,
                _back_layer if _modal == _back_target else None)
            _covered_overlay = (_panel is not None
                                and not getattr(_panel, "transient", True))
        except Exception:
            pass
        if _covered_overlay and _back_target is None:
            _back_target = _modal
    if _generic_game_menu:
        # Ren'Py's game-menu wrapper owns Return(), so Escape-style
        # dismissal cannot fall through into story code.
        _vnf_queue_back_action(Return(), cmd_args, generic_menu=True)
    elif _called_screen == "menu" and not _covered_overlay:
        # A startup picker may have neither a close action nor history.
        _vnf_client.push_event(_vnf_receipt(command="back", **_vnf_refusal(
            reason="custom_called_screen",
            error=_vnf_guidance(u"The game is waiting for a selection. "
                                u"Back cannot choose it. <Call state()> to see the available controls."))))
    elif _called_screen and not _covered_overlay:
        # `call screen` always owns the interaction even when its
        # screen is non-modal. Its caller may handle only named return
        # values, so Return(None) can fall through and replay work.
        # rewind() is not a substitute here: it stays a deliberate
        # rollback (moves story history) rather than a same-place
        # "close this UI" action, so the refusal points at the
        # visible control first and rewind only as the fallback
        # that DOES leave the console cleanly, at the cost of
        # moving the story backward.
        _vnf_client.push_event(_vnf_receipt(command="back", **_vnf_refusal(
            reason="custom_called_screen",
            error=_vnf_guidance(u"Screen '{}' is a custom called screen; generic "
                  u"'back' cannot safely choose its return value. "
                  u"<Use act()> on its visible Close or Release "
                  u"control" + (u", or <call rewind()> to roll back through "
                  u"it (rewind moves the story backward through "
                  u"the console; back never does)." if _vnf_game_allows_rewind()
                  else u" (this game disables rewind)."),
                      _called_screen))))
    elif _back_target:
        # A registered Show()-based overlay has no caller waiting on
        # a return value. The caller underneath, if any, stays live.
        try:
            _hide = (Hide(_back_target) if _back_layer is None
                     else Hide(_back_target, _layer=_back_layer))
        except TypeError:
            # Ren'Py 6.99's Hide takes no layer; 6.99.4's Function
            # does not restart the interaction.
            _hide = [Function(renpy.exports.hide_screen, _back_target, layer=_back_layer),
                     Function(renpy.exports.restart_interaction)]
        _vnf_queue_back_action(_hide, cmd_args, target=_back_target, layer=_back_layer)
    elif _modal not in (None, "choice", "nvl"):
        # An arbitrary custom `call screen` defines its own return
        # contract. Return(None) can fall through a caller that only
        # handles named values and replay cost-bearing work. Require
        # the screen's visible Close/Release action instead.
        _vnf_client.push_event(_vnf_receipt(command="back", **_vnf_refusal(
            reason="custom_modal",
            error=_vnf_guidance(u"A custom modal is active ('{}'); generic 'back' "
                  u"cannot safely choose its return value. "
                  u"<Use act()> on the visible Close or Release control" +
                  (u", or <call rewind()> to roll back through it "
                  u"(rewind moves the story backward; back never "
                  u"does)." if _vnf_game_allows_rewind()
                  else u" (this game disables rewind)."), _modal))))
    elif owner["menu"]:
        # A choice menu is live. A bare Return() here does not
        # "go back" — Ren'Py resolves the MENU with it, i.e. it
        # PICKS an option (resolved_by=shim, whatever value the
        # Return lands on) and runs that arm's side effects.
        # One live run (2026-08-19) tripled its inventory
        # this way: back at the storage menu re-executed the
        # collection arm on every call, 10 minutes each, and
        # the duplicated items persisted to the finale. Same
        # family as the wait-door auto-advance guard: never
        # send a naked Return into a live menu.
        # back_all sends overlays_only: its wording names no 'back'.
        _vnf_client.push_event(_vnf_receipt(command="back", **_vnf_refusal(
            reason="choice_active",
            error=_vnf_guidance((
                  u"Stopped: a choice is on screen, and closing it here"
                  if cmd_args.get("overlays_only") else
                  u"Did not go back: a choice is on screen, and going back here") +
                  u" would answer it rather than undo anything. Answer it "
                  u"<with act()>" + (u", or <use rewind()> to return to earlier story."
                  if _vnf_game_allows_rewind()
                  else u"; this game disables rewind, so use load for history.")))))
    else:
        _vnf_client.push_event(_vnf_receipt(command="back", **_vnf_refusal(
            nothing_to_close=True,
            reason="nothing_to_close",
            error="Nothing to close: no overlay or menu screen "
                  "is showing.")))

def _vnf_cmd_saves(cmd_name, cmd_args):
    """List metadata from the active engine save namespace, without loading."""
    offset, limit = cmd_args.get("offset", 0), cmd_args.get("limit", 50)
    if (_vnf_bi_type(offset) is not _vnf_bi_type(0) or offset < 0
            or _vnf_bi_type(limit) is not _vnf_bi_type(0) or not 1 <= limit <= 100):
        _vnf_client.push_event(_vnf_receipt(command="saves", **_vnf_refusal(
            reason="invalid_arguments", error="Use offset >= 0 and limit between 1 and 100.")))
        return
    try:
        # An isolated launch lists only its private saves.
        _vnf_isolate_save_locations()
        # list_slots is the engine's active FileLocation/MultiLocation view.
        # No filesystem path supplied by an agent can escape this namespace.
        import re as _save_re
        def slot_key(slot):
            text = _vnf_text(slot)
            parts = tuple((1, int(part)) if _save_re.match(r"^[0-9]+$", part) else (0, part)
                          for part in _save_re.split(r"([0-9]+)", text))
            return parts, text
        slots = _vnf_bi_sorted((slot for slot in renpy.loadsave.list_slots()
                       if isinstance(slot, basestring) and slot and not slot.startswith("_")),
                       key=slot_key)
        tag = _vnf_shared_save_tag()
        owners = None
        if tag is not None:
            # A shared save store: this slot's saves, then other vnflight
            # slots', then the player's.
            # Group and label each entry from the same selected archive.
            owners, shared_names = _VNF_NATIVE_DICT_TYPE(), _VNF_NATIVE_DICT_TYPE()
            for slot in slots:
                try:
                    metadata = _vnf_slot_metadata(slot)
                    shared_names[slot] = (_vnf_unescape_save_name(metadata.get("_save_name", ""))
                        if isinstance(metadata, _VNF_NATIVE_DICT_TYPE) else "")
                except _VNF_CONTROL_EXCEPTIONS:
                    raise
                except Exception:
                    metadata = None
                owners[slot] = _vnf_save_metadata_owner(metadata, tag)
            rank = {"own": 0, "slot": 1, "player": 2}
            slots = _vnf_bi_sorted(slots, key=lambda slot: rank[owners[slot]])
        try:
            # The same choice a load without slot makes.
            quick_load = _vnf_bare_quick_load_target()[0]
        except _VNF_CONTROL_EXCEPTIONS:
            raise
        except Exception:
            quick_load = None
        rows = []
        for slot in slots[offset:offset + limit]:
            try:
                if owners is not None:
                    name = shared_names[slot]
                else:
                    metadata = _vnf_slot_metadata(slot)
                    name = (_vnf_unescape_save_name(metadata.get("_save_name", ""))
                            if isinstance(metadata, _VNF_NATIVE_DICT_TYPE) else "")
                rows.append(dict(slot=_vnf_text(slot), name=_vnf_text(name)))
            except _VNF_CONTROL_EXCEPTIONS:
                raise
            except Exception:
                # A broken metadata entry still names the physical slot.
                rows.append(dict(slot=_vnf_text(slot), name="", metadata_unavailable=True))
            try:
                # The save time the game's own slots show, so the newest
                # (often an unnamed autosave) is recognisable.
                mtime = renpy.loadsave.slot_mtime(slot)
                if _vnf_bi_type(mtime) in (_vnf_bi_type(0), _vnf_bi_type(0.0)):
                    rows[-1]["time"] = mtime
            except _VNF_CONTROL_EXCEPTIONS:
                raise
            except Exception:
                pass  # A row without a time still names its slot.
            if quick_load is not None and slot == quick_load:
                rows[-1]["quick_load"] = True
            if owners is not None:
                rows[-1]["owner"] = owners[slot]
            if owners is not None and owners[slot] == "own":
                try:
                    # The game shows this slot's save, but an older copy in
                    # another save folder is someone else's: replacing the
                    # slot replaces it too, so save refuses without other.
                    hidden = _vnf_hidden_other_copies(_vnf_save_copies(slot, tag, slots))
                    if hidden:
                        rows[-1]["other_copies"] = _vnf_copies_owner(hidden)
                except _VNF_CONTROL_EXCEPTIONS:
                    raise
                except Exception:
                    pass  # The row still lists the save the game shows.
        # Named even when it is not on this page.
        extra = dict(quick_load_slot=_vnf_text(quick_load)) if quick_load else {}
        if owners is not None:
            extra["own_total"] = _vnf_bi_sum(1 for owner in owners.values() if owner == "own")
            if quick_load:
                # A load without slot refuses another's quick save without other=true.
                extra["quick_load_owner"] = owners.get(quick_load) or _vnf_save_owner_kind(quick_load, tag)
        _vnf_client.push_event(_vnf_receipt(command="saves", success=True,
            saves=rows, total=len(slots), offset=offset,
            next_offset=offset + limit if offset + limit < len(slots) else None, **extra))
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception as error:
        _vnf_client.push_event(_vnf_receipt(command="saves", success=False,
            reason="save_list_unavailable", error=_vnf_text(error)))

def _vnf_cmd_inspect(cmd_name, cmd_args):
    _inspect = _vnf_collect_inspect_data()
    _inspect["command"] = "inspect"
    _inspect["success"] = True
    _vnf_client.push_event(_vnf_receipt(**_inspect))

def _vnf_cmd_set(cmd_name, cmd_args):
    # Runtime config: set vnf_player attributes.
    # Batch mode: {"changes": {"key": val, ...}}
    _nonce = (cmd_args or {}).get("nonce") if cmd_args else None
    def _push_set_result(_event):
        if _nonce is not None:
            _event["nonce"] = _nonce
        _vnf_client.push_event(_event)
    _set_changes = cmd_args.get("changes", None)
    if _set_changes is not None and hasattr(
            _set_changes, "items"):
        _applied = []
        _errors = []
        # Reject an invalid profile before applying any of its fields.
        for _sk, _sv in _vnf_bi_sorted(_set_changes.items()):
            try:
                if not hasattr(vnf_player, _sk):
                    raise KeyError(_sk)
                _vnf_validate_setting(_sk, _sv)
            except Exception as _se:
                _errors.append(u"{}: {}".format(_sk, _vnf_text(_se)))
        if _errors:
            _push_set_result(_vnf_receipt(command="set", applied=[], errors=_errors,
                **_vnf_refusal(reason="invalid_setting", error=u"; ".join(_errors))))
            return
        # Apply mode toggles first; explicit pacing fields then override
        # their defaults identically on Python 2 and Python 3.
        _failed = []
        for _sk, _sv in _vnf_bi_sorted(_set_changes.items(), key=lambda pair: (
                0 if pair[0] in ("fast_forward", "turbo") else 1, pair[0])):
            if not hasattr(vnf_player, _sk):
                _failed.append(_sk)
                _errors.append(
                    u"Unknown key: '{}'".format(_sk))
                continue
            try:
                _old, _coerced = _vnf_set_config_key(_sk, _sv)
                _vnf_log(
                    "Config set: {} = {!r} (was {!r})"
                    .format(_sk, _coerced, _old))
                _applied.append(dict(
                    key=_sk, value=_coerced,
                    old_value=_old, setting_type=(
                        _vnf_setting_schema().get(_sk)
                        or getattr(_vnf_runtime, "adapter_settings", {}).get(_sk))[0]))
            except _VNF_CONTROL_EXCEPTIONS:
                raise
            except Exception as _se:
                _failed.append(_sk)
                _errors.append(u"{}: {}".format(
                    _sk, _vnf_text(_se)))
        if _errors:
            # The earlier entries stay applied, and a failed write may
            # have changed part of its own setting: may have applied.
            _push_set_result(_vnf_receipt(command="set", success=False,
                reason="settings_partly_applied", applied=_applied, failed=_failed,
                errors=_errors, mutation_may_have_applied=True, retry_safe=False,
                error=u"Settings partly applied. Applied: {}. Failed: {}.".format(
                    u", ".join(_vnf_text(row["key"]) for row in _applied) or u"none",
                    u"; ".join(_errors))))
            return
        _push_set_result(_vnf_receipt(command="set", success=True,
            applied=_applied, errors=None))
    else:
        # Single-key mode.
        _set_key = cmd_args.get("key", "")
        _set_val = cmd_args.get("value", None)
        _set_schema = _vnf_setting_schema()
        _set_schema.update(getattr(_vnf_runtime, "adapter_settings", {}))
        if (_set_key not in _set_schema or not _set_schema[_set_key][3]
                or not hasattr(vnf_player, _set_key)
                or callable(getattr(vnf_player, _set_key, None))):
            _push_set_result(_vnf_receipt(command="set", **_vnf_refusal(
                reason="invalid_setting",
                error=u"Unknown config key: '{}'".format(_set_key))))
        elif "value" not in cmd_args:
            # Query mode.
            _cur_val = getattr(vnf_player, _set_key)
            _push_set_result(_vnf_receipt(command="set",
                success=True,
                key=_set_key, value=_cur_val))
        else:
            # Validate before writing, as the batch path does: a bad value
            # is a refusal, while an error after the write may have applied.
            try:
                _vnf_validate_setting(_set_key, _set_val)
            except _VNF_CONTROL_EXCEPTIONS:
                raise
            except Exception as _set_exc:
                _push_set_result(_vnf_receipt(command="set", **_vnf_refusal(
                    reason="invalid_setting",
                    error=u"{}: {}".format(_set_key, _vnf_text(_set_exc)))))
                return
            try:
                _old_val, _coerced = _vnf_set_config_key(
                    _set_key, _set_val)
                _vnf_log(
                    "Config set: {} = {!r} (was {!r})"
                    .format(_set_key, _coerced,
                            _old_val))
                _push_set_result(_vnf_receipt(command="set",
                    success=True,
                    key=_set_key, value=_coerced,
                    old_value=_old_val))
            except _VNF_CONTROL_EXCEPTIONS:
                raise
            except Exception as _set_exc:
                # The write and its side effects run in one call; an error
                # can follow the write, so the setting may have changed.
                _push_set_result(_vnf_receipt(command="set",
                    success=False, reason="settings_partly_applied",
                    key=_set_key, mutation_may_have_applied=True,
                    retry_safe=False,
                    error=u"Setting {} may have partly applied: {}".format(
                        _set_key, _vnf_text(_set_exc))))

def _vnf_cmd_get_defaults(cmd_name, cmd_args):
    # Every declared domain has a wire form, including nullable sizes and
    # screen-name lists. A default profile must restore those too.
    _nonce = (cmd_args or {}).get("nonce") if cmd_args else None
    _gd_simple = {}
    _gd_schema = _vnf_setting_schema()
    _gd_schema.update(getattr(_vnf_runtime, "adapter_settings", {}))
    for _gdk, _gdv in _vnf_config_defaults.items():
        if _gdk not in _gd_schema or not _gd_schema[_gdk][3]:
            continue
        _gd_simple[_gdk] = _gdv
    _event = _vnf_receipt(command="get_defaults",
        success=True,
        defaults=_gd_simple,
    )
    if _nonce is not None:
        _event["nonce"] = _nonce
    _vnf_client.push_event(_event)

def _vnf_cmd_get_stats(cmd_name, cmd_args):
    try:
        _gs_inv, _gs_stats = _vnf_capture_inventory_stats()
        if _gs_inv is None and _gs_stats is None:
            return dict(success=False, reason="observation_unavailable",
                        error="Inventory/stats hook could not be sampled.")
        _gs_ev = _vnf_receipt(command="get_stats",
            success=True, _ts=_vnf_time.time())
        if _gs_inv is not None:
            _gs_ev["inventory"] = _gs_inv
        if _gs_stats is not None:
            _gs_ev["stats"] = _gs_stats
        _vnf_client.push_event(_gs_ev)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception as _gs_e:
        _vnf_client.push_event(_vnf_receipt(command="get_stats",
            success=False, reason="observation_unavailable", error=_vnf_text(_gs_e)))

# Register the built-in command handlers (including aliases).
# Their names are reserved at init -990 (_VNF_BUILTIN_COMMANDS), so a mod
# registering one at init -989 is refused with a visible adapter failure.
# The `custom_commands` field advertised in state/game_state lists only
# the commands beyond these built-ins (_vnf_mod_command_names).
_vnf_add_command_handler("start", _vnf_cmd_start, causal_boundary=True, capability="remote", builtin=True)
_vnf_add_command_handler("save", _vnf_cmd_save, capability="remote", builtin=True)
_vnf_add_command_handler("saves", _vnf_cmd_saves, capability="remote", builtin=True)
_vnf_add_command_handler("load", _vnf_cmd_load, causal_boundary=True, capability="remote", builtin=True)
_vnf_add_command_handler("rollback", _vnf_cmd_rollback, causal_boundary=True, capability="remote", builtin=True)
_vnf_add_command_handler("advance", _vnf_cmd_advance, causal_boundary=True, capability="remote", builtin=True)
_vnf_add_command_handler("step", _vnf_cmd_advance, causal_boundary=True, capability="remote", builtin=True)
_vnf_add_command_handler("next", _vnf_cmd_advance, causal_boundary=True, capability="remote", builtin=True)
_vnf_add_command_handler("rewind", _vnf_cmd_rewind, causal_boundary=True, capability="remote", builtin=True)
_vnf_add_command_handler("backward", _vnf_cmd_rewind, causal_boundary=True, capability="remote", builtin=True)
_vnf_add_command_handler("story_back", _vnf_cmd_rewind, causal_boundary=True, capability="remote", builtin=True)
_vnf_add_command_handler("replay", _vnf_cmd_replay, causal_boundary=True, capability="remote", builtin=True)
_vnf_add_command_handler("forward", _vnf_cmd_replay, causal_boundary=True, capability="remote", builtin=True)
_vnf_add_command_handler("story_forward", _vnf_cmd_replay, causal_boundary=True, capability="remote", builtin=True)
_vnf_add_command_handler("quit", _vnf_cmd_quit, causal_boundary=True, capability="remote", builtin=True)
_vnf_add_command_handler("skip_toggle", _vnf_cmd_skip_toggle, capability="remote", builtin=True)
_vnf_add_command_handler("auto_advance_on", _vnf_cmd_auto_advance_on, causal_boundary=True, capability="remote", builtin=True)
_vnf_add_command_handler("auto_advance_off", _vnf_cmd_auto_advance_off, capability="remote", builtin=True)
_vnf_add_command_handler("release_rewind_hold", _vnf_cmd_release_rewind_hold, causal_boundary=True, capability="remote", builtin=True)
_vnf_add_command_handler("fast_forward_on", _vnf_cmd_fast_forward_on, causal_boundary=True, capability="remote", builtin=True)
_vnf_add_command_handler("fast_forward_off", _vnf_cmd_fast_forward_off, capability="remote", builtin=True)
_vnf_add_command_handler("act", _vnf_cmd_act, capability="remote", builtin=True)
_vnf_add_command_handler("screenshot", _vnf_cmd_screenshot, capability="remote", builtin=True)
_vnf_add_command_handler("inventory_modify", _vnf_cmd_inventory_modify, causal_boundary=True, capability="debug-adapter-required", adapter="_vnf_apply_inventory_changes", builtin=True)
_vnf_add_command_handler("stats_modify", _vnf_cmd_stats_modify, causal_boundary=True, capability="debug-adapter-required", adapter="_vnf_apply_stats_changes", builtin=True)
_vnf_add_command_handler("back", _vnf_cmd_back, causal_boundary=True, capability="remote", builtin=True)
_vnf_add_command_handler("inspect", _vnf_cmd_inspect, capability="remote", builtin=True)
_vnf_add_command_handler("set", _vnf_cmd_set, capability="remote", builtin=True)
_vnf_add_command_handler("get_defaults", _vnf_cmd_get_defaults, capability="remote", builtin=True)
_vnf_add_command_handler("get_stats", _vnf_cmd_get_stats, capability="remote", builtin=True)
_vnf_add_command_handler("timed_observed", _vnf_cmd_timed_observed, capability="remote", builtin=True)
_vnf_add_command_handler("resync", _vnf_cmd_resync, capability="remote", builtin=True)
_vnf_add_command_handler("progress", _vnf_cmd_progress, capability="remote", builtin=True)
_vnf_add_command_handler("set_save_slot", _vnf_cmd_set_save_slot, capability="launch-only", builtin=True)
_vnf_add_command_handler("dump_tree", _vnf_cmd_dump_tree, capability="remote", builtin=True)
_vnf_add_command_handler("debug_crash", _vnf_cmd_debug_crash, capability="debug-only", builtin=True)

def _vnf_retry_pending_command():
    """The poller's repeating retry for a held command; restarts only when it ran."""
    held = _vnf_pending_command_box[0]
    _vnf_execute_pending_command()
    if _vnf_pending_command_box[0] is not held:
        renpy.exports.restart_interaction()

def _vnf_mod_command_names():
    """Registry command names that are NOT shim built-ins (for the
    agent-facing custom_commands advertisement)."""
    return [k for k in _vnf_command_handlers
            if k not in _VNF_BUILTIN_COMMAND_NAMES and _vnf_command_refusal(k) is None]

def _vnf_prepare_ui_command(cmd_data):
    """Keep an incoming UI act queued until its current frame is captured."""
    if not _vnf_is_mapping(cmd_data) or cmd_data.get("name") != "act":
        return True
    def presentation():
        # Revisions belong to the selected expected_interaction. Other
        # rebuilt controls must not retire an unchanged choice/button.
        if not (cmd_data.get("args") or {}).get("expected_interaction"):
            # Compatibility callers lacking a selected fingerprint retain
            # the conservative whole-surface check.
            return _vnf_signature_value(_vnf_runtime._vnf_current_interactions)
        # The handler revalidates the selected locator, binding, timeline
        # and owner. Unrelated countdowns/controls cannot stale that proof.
        return None
    if "_vnf_expected_surface" not in cmd_data:
        cmd_data["_vnf_expected_surface"] = presentation()
    def frame_wait_reason():
        # Diagnostics for the deadline refusal (RW hit it 4x/hour).
        if not _vnf_focus_snapshot_is_current():
            return "focus"
        if getattr(getattr(renpy.display, "interface", None), "restart_interaction", False):
            return "restart"
        return "key_frame"
    def defer_frame(reason=None):
        # Start only on an actual deferral, and retain the same deadline
        # across retries. A competing native action may have removed the
        # target; an unavailable frame must not retain its nonce forever.
        cmd_data["_vnf_defer_reason"] = reason or frame_wait_reason()
        deadline = cmd_data.setdefault("native_frame_deadline", _vnf_time_monotonic() + 2.0)
        if _vnf_time_monotonic() >= deadline:
            # The executor emits its existing terminal stale-surface
            # refusal without invoking the action handler.
            cmd_data["_vnf_surface_changed"] = True
            # No current frame arrived: the screen may be unchanged.
            cmd_data["_vnf_surface_unverified"] = True
            return True
        return False
    def layout_wait():
        if (_vnf_is_renpy6 and (_vnf_hyperlink_layout_pending()
                or ("native_frame_deadline" in cmd_data
                    and (not _vnf_focus_snapshot_is_current() or _vnf_key_frame_pending())))):
            return defer_frame("layout" if _vnf_hyperlink_layout_pending() else None)
        return None
    ready = layout_wait()
    if ready is not None:
        return ready
    if not _vnf_focus_snapshot_is_current() or _vnf_key_frame_pending():
        return defer_frame()
    try:
        _vnf_scrape_visible_screens(force=True)
    except _VNF_CONTROL_EXCEPTIONS:
        raise
    except Exception:
        return defer_frame("scrape")
    ready = layout_wait()
    if ready is not None:
        return ready
    if not _vnf_focus_snapshot_is_current() or _vnf_key_frame_pending():
        return defer_frame()
    cmd_data["_vnf_surface_changed"] = (
        cmd_data["_vnf_expected_surface"] != presentation())
    return True

def _vnf_execute_pending_command():
    """
    Execute a command that was found by the background poll thread.

    IMPORTANT: This is called from a screen timer action (vnf_command_poller
    screen) so that exceptions like JumpOutException propagate correctly
    through Ren'Py's interaction / event handling path.
    """
    if not vnf_player.enabled:
        _vnf_pending_command_box[0] = None
        return

    cmd_data = _vnf_pending_command_box[0]
    if cmd_data is None:
        return
    def hold():
        # The poller's one-shot timer stays spent while the box stays
        # filled (SDK timers keep their state across screen updates), and
        # interact callbacks run before the frame an act waits for. A held
        # command retries on the poller's repeating timer instead.
        _vnf_runtime.pending_command_held = cmd_data
    if (getattr(_vnf_runtime, "agent_action_depth", 0)
            and getattr(_vnf_runtime, "agent_action_scope", None)
                is getattr(_vnf_runtime, "native_dismiss_scope", None)):
        # An agent action is executing in this interaction (a due poller
        # timer can fire inside the shim's own synthetic events). Keep the
        # command boxed: the poller's retry timer runs it once that action
        # has finished. A child interaction the action opened has its own
        # scope and still takes commands.
        hold()
        return
    if (_vnf_client is not None
            and _vnf_client.has_pending_critical_events()):
        # Keep the prefetched command intact. The retained receipt ahead
        # of it is an ordering barrier; executing now could mutate the
        # game repeatedly while its acknowledgements remain unavailable.
        return

    if _vnf_reject_stale_polled_command(cmd_data):
        _vnf_pending_command_box[0] = None
        return

    back = _vnf_runtime._vnf_back_pending
    if back is not None:
        if (_vnf_is_mapping(cmd_data) and cmd_data.get("name") == "back"
                and cmd_data.get("nonce") == back["nonce"]):
            _vnf_pending_command_box[0] = None
            return
        if not (_vnf_is_mapping(cmd_data) and globals().get("_VNF_BUILTIN_COMMANDS", {}).get(
                cmd_data.get("name")) == "read"):
            hold()
            return  # Commands that change the game wait for the back's result.

    if (_vnf_is_mapping(cmd_data) and cmd_data.get("name") == "act"
            and not _vnf_prepare_ui_command(cmd_data)):
        hold()
        return

    if (_vnf_is_mapping(cmd_data) and cmd_data.get("name") == "timed_observed"
            and getattr(_vnf_runtime, "key_event_frame", None) is None):
        # An interact callback can run after focus invalidated the tree
        # and before draw_screen replaces it. Retry on the poller just
        # like a click. The handler still checks the exact timer id and
        # rejects a missing frame once the original deadline expires.
        now = _vnf_time_monotonic()
        if now < cmd_data.setdefault("native_frame_deadline", now + 2.0):
            hold()
            return

    # Clear the pending command BEFORE executing so the background
    # thread can start looking for the next one, and so the screen
    # timer doesn't re-fire for the same command.
    _vnf_pending_command_box[0] = None

    # cmd_data comes from json.loads via poll_command — it should be a dict.
    try:
        cmd_name = cmd_data["name"]
    except (KeyError, TypeError):
        try:
            cmd_name = cmd_data.get("name", "")
        except AttributeError:
            cmd_name = _vnf_text(cmd_data)
    try:
        cmd_args = cmd_data.get("args", {})
    except AttributeError:
        cmd_args = {}
    try:
        _cmd_nonce = cmd_data.get("nonce", None)
    except AttributeError:
        _cmd_nonce = None
    if _cmd_nonce is not None:
        _inflight = _vnf_runtime.native_command_pending
        if _inflight is not None and _inflight["nonce"] == _cmd_nonce:
            return  # A lease retry must not replace the original queued action.
        try:
            _cmd_args_copy = dict(cmd_args or {})
            _cmd_args_copy["nonce"] = _cmd_nonce
            if cmd_name == "back":
                _cmd_args_copy["instance_id"] = cmd_data.get("instance_id")
                _cmd_args_copy["reset_generation"] = cmd_data.get("reset_generation")
            cmd_args = _cmd_args_copy
        except Exception:
            pass
        _cached_result = _vnf_command_result_cache.get(_cmd_nonce)
        if _cached_result is not None:
            _vnf_log(u"Replaying cached command result for nonce {}".format(
                _cmd_nonce))
            _vnf_client.push_event_sync(dict(_cached_result))
            return

    _vnf_log(u"Received command: {} {}".format(cmd_name,
        "<masked>" if cmd_name == "after_input_text" else cmd_args))

    _adapter_command = cmd_name not in globals().get("_VNF_BUILTIN_COMMAND_NAMES", ())
    _adapter_entered = False
    # The handler declares a deferred receipt here (_vnf_owe_command_result).
    _dispatch = _VNF_NATIVE_DICT_TYPE(name=cmd_name, nonce=_cmd_nonce, owed=False, phase=None)
    _adapter_client = _vnf_client
    def _adapter_terminal():
        cached = _vnf_command_result_cache.get(_cmd_nonce)
        return (_cmd_nonce is not None and _vnf_is_mapping(cached)
                and cached.get("command") == cmd_name
                and cached.get("execution_pending") is not True)
    def _adapter_deferred():
        # _vnf_defer_command published a started receipt for this nonce;
        # its later finish() owns the result (DEVELOPER.md exemption). The
        # dispatcher's own pre-handler claim has the same status, so key on
        # expected_duration, which only a deferred-command receipt carries.
        cached = _vnf_command_result_cache.get(_cmd_nonce)
        return (_cmd_nonce is not None and _vnf_is_mapping(cached)
                and cached.get("command") == cmd_name
                and cached.get("execution_pending") is True
                and cached.get("status") == "started"
                and "expected_duration" in cached)
    def _adapter_failure_unchecked(reason, error):
        if not _adapter_command or not _adapter_entered:
            return False
        if _adapter_terminal():
            return True
        if reason == "adapter_control_transfer" and _adapter_deferred():
            # A deferred operation that jumps to its sequence label is the
            # documented shape; failing it here discarded the real finish()
            # receipt. Ordinary exceptions still report failure.
            return True
        if _dispatch["owed"]:
            return True  # The declared later publisher owns its receipt.
        _vnf_publish_command_result(_cmd_nonce, _vnf_receipt(command=cmd_name,
            nonce=_cmd_nonce, success=False, execution_pending=False, reason=reason,
            outcome_unconfirmed=True, mutation_may_have_applied=True,
            retry_safe=False, error=error,
            causal_boundary=_vnf_command_causal_boundaries.get(cmd_name, False)),
            _adapter_client.push_event_sync)
        return True
    def _adapter_failure(reason, error):
        # Keep delivery catches in another frame: a nested except in the
        # caller would replace its active native exception on Python 2.
        try:
            return _adapter_failure_unchecked(reason, error)
        except BaseException:
            return _adapter_command and _adapter_entered

    try:
        _handler = _vnf_command_handlers.get(cmd_name)
        if _handler is not None:
            _old_push_event = getattr(_vnf_client, "push_event", None)
            _old_push_event_sync = getattr(_vnf_client, "push_event_sync", None)
            _published_result = [False]
            def _claims_command_result(_event):
                """Stamp this command's receipt; True when its nonce owns delivery."""
                try:
                    if not (_vnf_is_mapping(_event)
                            and _event.get("type") == "command_result"
                            and _event.get("command") == cmd_name):
                        return False
                    if _event.get("nonce") in (None, _cmd_nonce):
                        _published_result[0] = True
                    _event.setdefault(
                        "causal_boundary",
                        _vnf_command_causal_boundaries.get(cmd_name, False))
                    if cmd_name == "back":
                        _event.setdefault("instance_id", cmd_args.get("instance_id"))
                        _event.setdefault("reset_generation", cmd_args.get("reset_generation"))
                    return _cmd_nonce is not None
                except Exception:
                    return False
            def _command_push(fallback):
                # A handler's own push of its receipt takes the one receipt
                # path (_vnf_publish_command_result): bind the nonce, cache
                # it, deliver ordered. return_item callers keep their stage
                # until the outbox holds the receipt; the sync path returns
                # None, so they re-published every tick.
                def push(_event, **_delivery):
                    if not _claims_command_result(_event):
                        return fallback(_event, **_delivery)
                    deliver = _old_push_event_sync
                    if _delivery.get("return_item") or not callable(deliver):
                        deliver = lambda event: _old_push_event(event, **_delivery)
                    if _delivery.get("return_item"):
                        return _vnf_publish_command_result(_cmd_nonce, _event, deliver, retried=True)
                    return _vnf_publish_command_result(_cmd_nonce, _event, deliver)
                return push
            if callable(_old_push_event):
                _vnf_client.push_event = _command_push(_old_push_event)
            if callable(_old_push_event_sync):
                _vnf_client.push_event_sync = _command_push(_old_push_event_sync)
            try:
                _dispatch["phase"] = "checking"  # The dispatcher's own admission checks.
                _refusal = _vnf_command_refusal(cmd_name)
                _flow_refusal = None if _refusal else _vnf_flow_command_refusal(cmd_name, cmd_args)
                if _refusal:
                    _handler_result = _vnf_refusal(reason="command_not_permitted", error=_refusal)
                elif _flow_refusal is not None:
                    _handler_result = _flow_refusal
                elif cmd_name == "act" and cmd_data.get("_vnf_surface_changed"):
                    _handler_result = _vnf_refusal(reason="stale_surface",
                        error=("Did not act: the current screen could not be confirmed in time "
                               "(waited on: {}), so this action did not run. Read state and choose "
                               "again.".format(cmd_data.get("_vnf_defer_reason") or "frame")
                               if cmd_data.get("_vnf_surface_unverified") else
                               "Did not act: the screen changed before this action could run. "
                               "Read state and choose again."),
                        defer_reason=cmd_data.get("_vnf_defer_reason"),
                        error_code="stale_surface")
                else:
                    # A built-in starts as its registration declares
                    # (_VNF_BUILTIN_COMMANDS) and may mark its own phases
                    # (_vnf_command_phase); an adapter's has no phase.
                    _dispatch["phase"] = None if _adapter_command else (
                        "executing" if globals().get("_VNF_BUILTIN_COMMANDS", {}).get(cmd_name) == "changes"
                        else "checking")
                    if _adapter_command and _cmd_nonce is not None:
                        # Claim the nonce before game code can enter another
                        # interaction. Its pending receipt also releases the
                        # bridge lease so that interaction can receive input.
                        _vnf_publish_command_result(_cmd_nonce, _vnf_receipt(command=cmd_name,
                            nonce=_cmd_nonce, success=True, execution_pending=True,
                            status="started", retry_safe=False,
                            causal_boundary=_vnf_command_causal_boundaries.get(cmd_name, False)),
                            _old_push_event_sync)
                    _adapter_entered = _adapter_command
                    _prior_dispatch = getattr(_vnf_runtime, "command_dispatch", None)
                    _vnf_runtime.command_dispatch = _dispatch
                    try:
                        _handler_result = _handler(cmd_name, cmd_args)
                    finally:
                        _vnf_runtime.command_dispatch = _prior_dispatch
            finally:
                if callable(_old_push_event):
                    _vnf_client.push_event = _old_push_event
                if callable(_old_push_event_sync):
                    _vnf_client.push_event_sync = _old_push_event_sync
            if _adapter_entered and _adapter_terminal():
                return  # An explicit handler receipt is authoritative.
            if not _vnf_is_mapping(_handler_result) and not _published_result[0]:
                # Only a handler that declared its deferred receipt may
                # return without one. A broken adapter must not
                # repeat its effects at each lease expiry or leave all
                # later commands behind it forever.
                if not _dispatch["owed"]:
                    _vnf_log(u"Command handler returned no result: {}".format(cmd_name))
                    _handler_result = dict(success=False, execution_pending=False,
                        reason="adapter_no_result", outcome_unconfirmed=True,
                        mutation_may_have_applied=True, retry_safe=False,
                        error="The command handler returned no result. Its effects are "
                              "unconfirmed; do not repeat it with a new nonce.")
            if _vnf_is_mapping(_handler_result):
                _handler_result = dict(_handler_result)
                if _handler_result.get("success") is False and not _handler_result.get("reason"):
                    _handler_result["reason"] = "command_failed"  # Every failure names a reason.
                if _adapter_entered:
                    _handler_result.setdefault("execution_pending", False)
                _handler_result["command"] = cmd_name
                _handler_result = _vnf_receipt(**_handler_result)
                _handler_result.setdefault(
                    "causal_boundary",
                    _vnf_command_causal_boundaries.get(cmd_name, False))
                if _cmd_nonce is not None:
                    _handler_result["nonce"] = _cmd_nonce
                    _vnf_publish_command_result(_cmd_nonce, _handler_result)
                else:
                    _vnf_client.push_event(_handler_result)
        else:
            _vnf_log("Unknown command: " + cmd_name)
            _event = _vnf_receipt(command=cmd_name, **_vnf_refusal(
                reason="unknown_command", error="Unknown command"))
            if _cmd_nonce is not None:
                _vnf_publish_command_result(_cmd_nonce, _event)
            else:
                _vnf_client.push_event(_event)

    except _VNF_CONTROL_EXCEPTIONS:
        # Re-raise ALL Ren'Py control-flow exceptions:
        # JumpException, JumpOutException, CallException,
        # QuitException, FullRestartException, etc.
        # These MUST propagate or the game hangs / crashes.
        _adapter_failure("adapter_control_transfer",
            "The command transferred native control before confirming its result. "
            "Its effects are unconfirmed; do not repeat it with a new nonce.")
        raise
    except Exception as e:
        if getattr(e, "_vnf_load_state_changed", False):
            raise  # The handler already retained the terminal unsafe-load receipt.
        if _adapter_failure("adapter_command_failed", _vnf_text(e, "unknown command failure")):
            return
        _vnf_log(u"Command failed: {} - {}".format(
            cmd_name, _vnf_text(e, "unknown command failure")))
        if _dispatch["phase"] == "checking":
            # Raised by a check, before anything ran (_vnf_command_phase).
            _event = _vnf_receipt(command=cmd_name, **_vnf_refusal(reason="precheck_failed",
                error=u"Did not run: a check before it failed: {}".format(
                    _vnf_text(e, "unknown command failure"))))
        elif _dispatch["phase"] == "executing":
            # For save/load the saves list shows what the command changed.
            _error = _vnf_text(e, "unknown command failure")
            _event = _vnf_receipt(command=cmd_name, success=False, reason="command_failed",
                outcome_unconfirmed=True, mutation_may_have_applied=True, retry_safe=False,
                error=_vnf_guidance(u"{} The command may already have taken effect; check "
                                    u"<saves()> before repeating it.", _error)
                if cmd_name in ("save", "load") else
                u"{} The command may already have taken effect; read state before repeating it.".format(_error))
        else:
            _event = _vnf_receipt(command=cmd_name, success=False, reason="command_failed",
                error=_vnf_text(e, "unknown command failure"),
            )
        if cmd_name == "back":
            _event["instance_id"] = cmd_args.get("instance_id")
            _event["reset_generation"] = cmd_args.get("reset_generation")
        if _cmd_nonce is not None:
            _event["nonce"] = _cmd_nonce
            _vnf_publish_command_result(_cmd_nonce, _event)
        else:
            _vnf_client.push_event(_event)
    except BaseException as e:
        if _vnf_native_control_transfer(e):
            _adapter_failure("adapter_control_transfer",
                "The command transferred native control before confirming its result. "
                "Its effects are unconfirmed; do not repeat it with a new nonce.")
        raise

# 7.x/8.x command execution via interact_callbacks (6.x uses the
# inline _vnf_6x_poll_and_execute instead).  interact_callbacks
# runs at the START of each interaction — including the one that
# the poll worker's restart_interaction() triggers — which makes
# it a reliable execution point across contexts (main menu etc.).
_vnf_6x_ic_poll = _VNF_NATIVE_LIST_TYPE([None])
def _vnf_interact_execute_command():
    """Execute pending commands from interact_callbacks context.

    Polling itself is the background worker's job; the fallback
    main-thread poll below only engages when that worker is dead
    (it blocks the UI for up to the HTTP timeout, and a second
    live poller could pop a queued command the worker then
    overwrites).
    """
    if not vnf_player.enabled:
        return
    command_thread = _vnf_runtime.poll_workers.get("command", {}).get("thread")
    # Degraded-mode fallback poll (rate-limited, worker dead only).
    _now = _vnf_clock()
    _poll_epoch = getattr(_vnf_runtime, "command_poll_epoch", None)
    if (_vnf_pending_command_box[0] is None
            and _poll_epoch is not None
            and (_vnf_6x_ic_poll[0] is None or _now - _vnf_6x_ic_poll[0] > 0.2)
            and _vnf_client and _vnf_client.slot_id
            and not _vnf_client.has_pending_critical_events()
            and (command_thread is None or not command_thread.is_alive())):
        _vnf_6x_ic_poll[0] = _now
        try:
            cmd = _vnf_client.poll_command()
            if cmd is not None:
                _vnf_buffer_polled_command(cmd, _poll_epoch)
        except Exception:
            pass
    if (_vnf_pending_command_box[0] is not None
            and not _vnf_client.has_pending_critical_events()):
        _vnf_execute_pending_command()
    # Native action queue is NOT executed here — interact_callbacks
    # runs before event processing, so EndInteraction from
    # end_interaction(rv) would propagate uncaught on Ren'Py 7.x.
    # The vnf_command_poller screen timer handles it instead
    # (screen timers run during event processing where
    # EndInteraction IS caught).
_vnf_interact_execute_command = _vnf_observer_hook(_vnf_interact_execute_command)
if not _vnf_is_renpy6:
    _vnf_register_engine_callback("interact_callbacks", _vnf_interact_execute_command)

# Observe after rendering, and retry during idle interactions. A single
# interact callback can be throttled during a rapid ending -> menu change
# and never run again. Before render, _start_store's transient menu=False
# is also not reliable evidence that a new playthrough has begun.
def _vnf_context_interact_callback():
    if _vnf_focus_snapshot_is_current():
        _vnf_detect_context()

if not _vnf_is_renpy6:
    _register_periodic(_vnf_context_interact_callback, 0.2)

# Turbo reconciliation: picks up vnf_player.turbo when it was set
# outside the `set` command (launch profile / mod / console) on the
# first interaction.  Wrapped like the other callbacks so a turbo
# failure can never propagate into the game's interact loop.
def _vnf_turbo_interact_callback():
    if vnf_player.enabled:
        _vnf_sync_turbo()

_vnf_register_engine_callback("interact_callbacks",
    _vnf_safe_periodic(_vnf_turbo_interact_callback))

