"""Shared contracts for actionable data emitted by the Ren'Py shim."""

from __future__ import annotations

import base64
import binascii

# Increment only for an incompatible bridge/shim wire-contract change. Both
# sides refuse a mismatch, and there is no legacy protocol branch: 1 is the
# first published contract (the pre-release numbering was reset with 0.9).
#
# The frozensets below pin ITEM shapes (interactions, buttons, choices) and the
# choice-request payload. Screen-level event keys — overlay_screens,
# overlay_texts_by_screen, overlay_retained_screens, overlay_generations,
# modal_overlay_screens — are deliberately NOT enumerated here: consumers read
# them with .get() and ignore what they do not know, so a new sibling key is
# additive and needs no version bump. Adding a field to an item dict does.
SHIM_PROTOCOL_VERSION = 1

# One public health contract for admission, waiting and CLI/MCP presentation.
TRANSPORT_HEALTH = {
    "healthy": dict(blocks_commands=False, aborts_inflight_waits=False, visible=False, recovery="none", message="Delivery is healthy."),
    "retrying": dict(blocks_commands=True, aborts_inflight_waits=False, visible=True, recovery="automatic", message="Delivery is retrying automatically; new actions are paused."),
    "degraded": dict(blocks_commands=True, aborts_inflight_waits=False, visible=True, recovery="automatic", message="Delivery remains unavailable; automatic retries continue and new actions are paused."),
    "suspended": dict(blocks_commands=True, aborts_inflight_waits=True, visible=True, recovery="manual", message="Shim delivery suspended. Use {recover} to inspect or retry receipt delivery."),
}

def transport_health(report):
    report = report if isinstance(report, dict) else {}
    health = dict(TRANSPORT_HEALTH.get(report.get("state", "healthy"), TRANSPORT_HEALTH["suspended"]))
    if report.get('reason') == 'generation_transition_failed':
        health.update(recovery='restart', message='Bridge generation publication failed. Restart the bridge to recover the durable record; retrying shim delivery cannot repair it.')
    elif report.get("state") == "suspended" and report.get("retryable") is False:
        health.update(recovery="restart", message="Delivery content was rejected and cannot be repaired by retrying the same receipt. Fix the shim or adapter and relaunch; the original action may already have run.")
    journal = report.get("journal") if isinstance(report.get("journal"), dict) else {}
    cause = journal.get("error")
    if (report.get("reason") == "event_journal_unavailable" and health["blocks_commands"]
            and isinstance(cause, str) and cause):
        # Name the OS cause, and that saves/screenshots/progress wait too.
        health["message"] += (" Cause: the bridge cannot write its event journal ({}). Saves, "
                              "screenshots and progress also wait until storage recovers.".format(cause))
    lost = report.get("rejected_gap_count", 0)
    if type(lost) is int and lost > 0:
        health["visible"] = True
        health["message"] += " {} story gap(s) were rejected; the transcript may be incomplete.".format(lost)
    if "{recover}" in health["message"]:
        # The reading process names its own recovery tool.
        from .format import tool_ref
        health["message"] = health["message"].replace("{recover}", tool_ref("recover_transport"))
    return health


BRIDGE_ERROR_RULES = {
    **{reason: ("retry", True) for reason in (
        "event_journal_unavailable", "reservation_busy", "reset_storage_unavailable", "generation_commit_pending",
        "transaction_storage_unavailable", "command_storage_unavailable",
        "credential_generation_conflict", "reservation_capacity_exhausted",
        "slot_capacity_exhausted", "claim_effect_unavailable", "free_effect_unavailable",
        "archive_metadata_capacity", "override_audit_unavailable", "reservation_not_claimed",
        "no_registered_game", "unclaimed_shim_instance", "shim_transport_retrying",
        "registration_connection_closed",
        "shim_transport_degraded",
        "credential_overloaded", "bridge_overloaded",
    )},
    **{reason: ("reject", True) for reason in (
        "invalid_payload", "invalid_transport_report", "input_conflict", "command_rejected",
        "transport_recovery_refused", "shim_transport_suspended", "invalid_shim_instance",
        "invalid_shim_position", "invalid_shim_lane", "expired_shim_position", "invalid_transport_position",
        "unknown_action_nonce", "nonce_family_mismatch", "screenshot_unavailable", "registration_rejection_unavailable",
        "invalid_field", "invalid_slot_id", "invalid_admin_override", "multiple_credentials",
        "invalid_game_pid", "invalid_archive_binding", "invalid_route", "unknown_route",
        "transaction_binding_required", "shim_requires_slot_prefix",
        "invalid_registration_identity", "invalid_reservation_fields", "invalid_shim_credential_digest",
        "invalid_cleanup_operation", "cleanup_unverified",
    )},
    **{reason: ("reject", False) for reason in (
        "origin_rejected", "invalid_credential", "admin_override_requires_admin",
        "admin_required", "launcher_required", "unknown_reservation", "unknown_launcher",
        "reservation_payload_conflict", "reservation_identity_retired", "credential_already_bound",
        "reservation_retired", "foreign_reservation", "reservation_credential_required",
        "shim_credential_required", "route_role_forbidden",
        "already_claimed", "reservation_ended", "game_identity_conflict", "process_identity_conflict",
        "registration_process_unverified",
        "archive_requires_old_bridge", "archive_credential_conflict", "archive_binding_conflict",
        "retired_or_unscoped_route", "registration_binding_conflict", "ambiguous_game_alias",
        "historical_credential_required", "transaction_binding_conflict", "result_unavailable",
        "shim_protocol_mismatch", "slot_closed", "unsupported_legacy_action", "inventory_writes_retired",
        "shim_predecessor_mismatch", "retired_shim_instance",
        "reset_identity_mismatch", "reset_scope_changed",
        "bridge_closing",
    )},
    "bridge_fault": ("fault", True),
    "generation_transition_failed": ("fault", False),
}
BRIDGE_ERROR_CLASSES = {reason: rule[0] for reason, rule in BRIDGE_ERROR_RULES.items()}


def bridge_error_payload(data, reason=None):
    """An error producer must declare its reason; status never supplies policy."""
    result = dict(data) if isinstance(data, dict) else {"error": str(data)}
    reason = reason if reason is not None else result.get("error_reason")
    if reason not in BRIDGE_ERROR_RULES:
        raise ValueError("Bridge error requires a declared reason: {!r}".format(reason))
    error_class, repairable = BRIDGE_ERROR_RULES[reason]
    result.update(error_class=error_class, error_reason=reason, repairable=repairable)
    return result

INPUT_OPERATION_FIELDS = frozenset({
    "operations", "control_id", "units", "value", "range", "step", "integer_range",
})

ADJUSTMENT_RESULT_FIELDS = frozenset({
    "operation", "control_id", "units", "requested_value", "applied_value",
    "observed_value", "readback_status", "readback_reason",
})

DRAG_ROLE_SETS = (["drag_source"], ["drop_target"], ["drag_source", "drop_target"])
DRAG_PHASES = ("admitted", "prepared", "pressed", "moved", "released", "completed", "cancelled")
DRAG_READBACK_FIELDS = frozenset({
    "source_control_id", "target_control_id", "computed_target_status",
    "computed_target_control_id", "callback_observations", "callback_observation_status", "initial_position",
    "final_position", "coordinate_space", "readback_status", "readback_reason",
    "target_label", "computed_target_label",
})
DRAG_RESULT_FIELDS = DRAG_READBACK_FIELDS | frozenset({
    "operation", "outcome", "drag_phase", "input_started", "press_delivered",
    "movement_observed", "release_delivered", "execution_applied", "retry_safe",
    "cancellation_reason", "cleanup_status", "gesture_completed", "drag_render_pending", "target_matched",
})


def _drag_control_id(value):
    return isinstance(value, str) and value.startswith("input:") and len(value) > 6


def _drag_number(value):
    return type(value) in (int, float) and -1e300 < value < 1e300


def drag_result_error(payload: dict, *, readback=False) -> str | None:
    """Validate bounded native observations without interpreting game acceptance."""
    if readback and (set(payload) - DRAG_READBACK_FIELDS
            or not all(_drag_control_id(payload.get(k)) for k in ("source_control_id", "target_control_id"))):
        return "Invalid drag_readback endpoints or fields."
    for key in ("source_control_id", "target_control_id", "computed_target_control_id"):
        if key in payload and not _drag_control_id(payload[key]):
            return "Invalid drag control id."
    for key in ("input_started", "press_delivered", "movement_observed", "release_delivered",
                "gesture_completed", "drag_render_pending", "execution_applied", "retry_safe", "target_matched"):
        if key in payload and type(payload[key]) is not bool:
            return key + " must be boolean."
    if "drag_phase" in payload and payload["drag_phase"] not in DRAG_PHASES:
        return "Invalid drag phase."
    if "cleanup_status" in payload and payload["cleanup_status"] not in (
            "not_needed", "retained", "owner_gone", "foreign_preserved", "unconfirmed"):
        return "Invalid drag cleanup status."
    for key in ("target_label", "computed_target_label"):
        if key in payload and (not isinstance(payload[key], str) or len(payload[key]) > 512):
            return "Invalid drag target label."
    for key in ("readback_reason", "cancellation_reason"):
        if key in payload and (not isinstance(payload[key], str) or len(payload[key]) > 512):
            return "Invalid drag reason."
    if "readback_status" in payload and payload["readback_status"] not in (
            ("observed", "unavailable") if readback else ("pending", "observed", "unavailable")):
        return "Invalid drag readback status."
    if readback and "readback_status" not in payload:
        return "Missing drag readback status."
    for key in ("initial_position", "final_position"):
        if key in payload and (not isinstance(payload[key], list) or len(payload[key]) != 2
                or not all(_drag_number(v) for v in payload[key])):
            return "Drag positions must be finite numeric pairs."
    if any(key in payload for key in ("initial_position", "final_position", "coordinate_space")):
        if payload.get("coordinate_space") != "draggroup_local":
            return "Drag positions require draggroup_local coordinates."
    if payload.get("readback_status") == "observed" and "final_position" not in payload:
        return "Observed drag readback requires final_position."
    if payload.get("readback_status") == "unavailable" and "final_position" in payload:
        return "Unavailable drag readback cannot claim final_position."
    status = payload.get("computed_target_status")
    if status is not None and status not in ("observed", "none", "unavailable"):
        return "Invalid computed drag target status."
    if "computed_target_control_id" in payload and status != "observed":
        return "Computed drag target requires observed status."
    if "callback_observations" in payload:
        callbacks = payload["callback_observations"]
        if payload.get("callback_observation_status") not in ("complete", "truncated", "unavailable"):
            return "Drag callbacks require an observation status."
        if not isinstance(callbacks, list) or len(callbacks) > 32:
            return "Invalid drag callback observations."
        if payload["callback_observation_status"] == "unavailable" and callbacks:
            return "Unavailable drag callbacks cannot report observations."
        for callback in callbacks:
            if (not isinstance(callback, dict)
                    or set(callback) - {"name", "status", "source_control_ids", "target_control_id", "return_value", "exception_type"}
                    or callback.get("name") not in ("dragging", "dragged", "dropped", "drop_allowable")
                    or callback.get("status") not in ("returned", "raised")
                    or not isinstance(callback.get("source_control_ids"), list)
                    or len(callback["source_control_ids"]) > 16
                    or not all(_drag_control_id(v) for v in callback["source_control_ids"])
                    or (callback.get("target_control_id") is not None and not _drag_control_id(callback["target_control_id"]))):
                return "Invalid drag callback observation."
            if callback["status"] == "raised":
                if (not isinstance(callback.get("exception_type"), str) or not callback["exception_type"]
                        or len(callback["exception_type"]) > 128 or "return_value" in callback):
                    return "Invalid drag callback exception."
                continue
            value = callback.get("return_value")
            if not isinstance(value, dict) or set(value) - {"type", "value"}:
                return "Invalid typed drag callback return."
            kind = value.get("type")
            if kind in ("none", "opaque"):
                if "value" in value:
                    return "Opaque/None drag callback return has no value."
            elif kind not in ("bool", "int", "float", "str"):
                return "Invalid drag callback return type."
            elif (type(value.get("value")) is not {"bool": bool, "int": int, "float": float, "str": str}[kind]
                    or (kind in ("int", "float") and not _drag_number(value["value"]))
                    or (kind == "str" and len(value["value"]) > 512)):
                return "Invalid drag callback return value."
    if "callback_observation_status" in payload and payload["callback_observation_status"] not in (
            "complete", "truncated", "unavailable"):
        return "Invalid drag callback observation status."
    if not readback:
        if "outcome" in payload and payload["outcome"] not in ("completed", "refused", "cancelled", "observation_unconfirmed"):
            return "Invalid drag outcome."
        if "click_executed" in payload or "accepted" in payload or "drop_accepted" in payload:
            return "Drag cannot report click execution or game acceptance."
        if payload.get("gesture_completed") is True and payload.get("release_delivered") is not True:
            return "Completed drag requires native release."
        if any(payload.get(k) is True for k in ("press_delivered", "movement_observed", "release_delivered")):
            if payload.get("input_started") is not True:
                return "Native drag phases require input_started."
        if payload.get("execution_applied") is False and any(payload.get(k) is True for k in (
                "input_started", "press_delivered", "movement_observed", "release_delivered")):
            return "Drag effects cannot be reported as unapplied."
        if payload.get("retry_safe") is True and (payload.get("execution_applied") is not False
                or payload.get("input_started") is not False):
            return "Only proven pre-effect drag refusal may be retry safe."
        if payload.get("outcome") == "refused" and (payload.get("execution_applied") is not False
                or payload.get("input_started") is not False or payload.get("release_delivered") is not False):
            return "Drag refusal requires explicit no-effect evidence."
        if "target_matched" in payload:
            if (payload.get("gesture_completed") is not True
                    or status not in ("observed", "none")
                    or payload["target_matched"] != (payload.get("computed_target_control_id") == payload.get("target_control_id"))):
                return "Drag target match requires consistent native completion evidence."
        if payload.get("success") is True and payload.get("outcome") in ("refused", "cancelled", "observation_unconfirmed"):
            return "Drag failure outcome cannot report success."
        if payload.get("type") == "command_result" and payload.get("success") is True and not payload.get("execution_pending"):
            if payload.get("gesture_completed") is not True or payload.get("release_delivered") is not True:
                return "Drag success requires a completed native gesture."
    return None

SHIM_OPERATION_LOCK_TIMEOUT = 1.0
SHIM_COMMAND_POLL_MARGIN = 1.0

# The shim's built-in commands of kind "read" (_VNF_BUILTIN_COMMANDS in
# vnflight.rpy): they change nothing, so a late receipt corrects nothing.
SHIM_READ_COMMANDS = frozenset({
    "saves", "inspect", "get_defaults", "get_stats", "progress", "dump_tree", "screenshot",
})


# These refusals prove that the attempted write was not applied. Consumers
# may retry the same payload; arbitrary 5xx replies do not prove that outcome.
WRITE_REFUSALS = {
    "reservation_busy": (503, "Reservation is busy; retry with the same nonce."),
    "reset_storage_unavailable": (503, "Reset was not applied; retry after storage recovers."),
}


def write_refusal(reason):
    status, message = WRITE_REFUSALS[reason]
    return status, dict(error=reason, message=message, retryable=True, outcome="not_applied")


def retryable_write_refusal(status, body):
    return (status == 503 and isinstance(body, dict)
            and body.get("error") in WRITE_REFUSALS and body.get("retryable") is True)


# One reason vocabulary for command results. A shim receipt, a bridge
# transaction or a client result names its reason from this table; host code
# compares reasons, never shim prose. A drift test reads every reason
# literal in vnflight.rpy and every host comparison and fails on drift.
#
# The category says what the reason means for the act:
#   not_dispatched  the bridge never handed the act to the game
#   refused         the game received it and refused before anything ran
#   failed          it started and failed
#   unconfirmed     effects may have applied
#   diagnostic      not an action outcome (events, transport, resume causes)
# Verdicts still come from execution evidence (delivery, execution_applied,
# mutation_may_have_applied, outcome_unconfirmed); only a receipt without
# delivery falls back to its reason being not_dispatched.
ACTION_REASON_CATEGORIES = {
    # stale_surface is also the shim's own pre-execution refusal; its receipt
    # says delivery "sent", which tells the two apart.
    **{reason: "not_dispatched" for reason in (
        "stale_surface", "admission_revoked_before_dispatch",
        "decision_expired_before_dispatch", "reset_before_dispatch",
        # A generic command retired behind an unanswered head (bridge).
        "queue_expired_before_dispatch",
        # A queued load a timeline change discarded before dispatch.
        "load_superseded_before_dispatch",
    )},
    # A shim refusal is built by _vnf_refusal (nothing ran). timeline_superseded
    # is also the bridge's word for a command the timeline overtook; a receipt
    # for one already dispatched states outcome_unconfirmed, which outranks this.
    **{reason: "refused" for reason in (
        "action_in_flight", "already_selected", "ambiguous_interaction", "binding_unproven",
        "choice_active", "choice_hidden", "choice_unmapped", "choice_viewport_unavailable", "command_not_permitted",
        "confirmation_pending", "control_unavailable", "custom_called_screen", "custom_modal",
        "dismiss_unbound", "dismiss_unsupported", "engine_startup", "exception_screen", "hard_pause",
        "insensitive_screen", "interaction_disabled", "interaction_not_current", "invalid_arguments",
        "invalid_external_url", "invalid_load_arguments", "invalid_save_arguments",
        "invalid_start_label", "key_route_changed", "load_blocked_in_replay", "menu_changed",
        "menu_not_current", "no_active_choice_request", "no_active_menu", "no_matching_interaction",
        "nonce_required", "not_at_main_menu", "nothing_to_advance", "nothing_to_close",
        "operation_required", "pause_not_dismissable", "pending_request_unreadable", "precheck_failed",
        "quit_in_progress",
        "request_publication_refused", "save_alias_collision", "save_backend_unverifiable",
        "save_blocked_in_replay", "save_case_collision", "save_disabled", "save_exists",
        "save_not_own", "save_path_too_long", "stale_interaction", "start_label_not_permitted",
        "start_label_unavailable", "timed_decision_changed", "timeline_superseded", "generation_superseded",
        "title_context_nested", "unknown_command", "unsupported_operation",
        "unsupported_save_slot_encoding", "advance_frame_unavailable", "confirmation_unavailable",
        # advance refusals
        "call_screen_active", "dialogue_control_required", "dialogue_dismiss_blocked", "game_error_active",
        "game_menu_active", "input_active", "main_menu_active", "modal_active", "overlay_active",
        "vnflight_disabled",
        # adjust and drag preflight
        "drag_disabled", "drag_endpoint_unavailable", "drag_group_mismatch", "invalid_adjustment",
        "invalid_drag_target", "operation_unavailable", "pointer_owned",
        # rewind, replay and skip refusals
        "context_blocks_rollback", "menu_blocks_rollback", "no_checkpoint_yet", "no_roll_forward",
        "rewind_to_choice_unsupported", "no_earlier_choice", "fewer_earlier_choices",
        "replay_choice_unavailable", "replay_skips_choice_setup", "rollback_disabled_by_game",
        "screen_blocks_rollback", "screen_blocks_rollforward", "screen_blocks_skip",
        "screen_command_unverified", "skip_unseen_text", "skipping_disabled_by_game",
        "skipping_main_menu", "skipping_unavailable",
        # Queued work replaced or cancelled, start/load/save/set checks
        "replaced_before_execution", "save_slot_not_found", "existing_saves_unverifiable",
        "load_error", "invalid_setting",
        # Reasons a receipt carries through a variable: advance's pre-checks,
        # a hyperlink frame wait, and the live checks that refuse a queued
        # click (bindings, key routes, sliders).
        "advance_context_changed", "advance_pause_ended", "advance_dialogue_changed",
        "hyperlink_frame_timeout", "binding_changed",
        "unknown_key_routing", "unknown_key_configuration", "unknown_key_prelude",
        "slider_scope_changed", "slider_frame_unavailable", "slider_unavailable", "pointer_in_use",
        "unsupported_bar", "insensitive_bar", "unknown_value_owner", "unsupported_value_provider",
        "protected_destination", "protected_or_unknown_destination", "unsupported_adjustment_callback",
        "unsupported_value_configuration", "unsupported_adjustment_range",
        "unsupported_slider_callback", "unproven_slider_callback",
        # A key route the live check no longer proves (_vnf_key_consumer).
        "engine_owned_key", "key_not_effective", "key_frame_unavailable", "unsupported_key_syntax",
        # A delayed button act stopped while only its outline was shown.
        "button_observation_cancelled", "button_observation_failed",
        # Act on a menu's prompt text, which is not a choice.
        "menu_caption",
        # A quick-save rotation that failed with nothing to move.
        "quick_save_rotation_refused",
    )},
    **{reason: "failed" for reason in (
        "cancelled", "click_not_taken",
        "dismissal_declined", "dismissal_taken_by_game", "load_bookkeeping_failed",
        "native_click_not_completed", "native_exception", "observation_unavailable",
        "save_list_unavailable",
        "setup_applied_choice_unreachable", "setup_returned", "target_activation_changed",
        "target_focus_unavailable", "target_hover_ended_interaction", "focus_geometry_unavailable",
        "drag_accumulator_unproven", "drag_context_changed", "drag_foreign_carry_unproven",
        "drag_geometry_unproven", "drag_native_exception", "drag_prepare_failed", "drag_press_not_grabbed",
        "drag_scope_changed", "drag_source_focus_changed", "drag_target_moved", "drag_timeout",
        "player_pointer_takeover", "pointer_claim_unavailable", "quit_cancelled", "quit_declined", "quit_failed",
        # Every failed receipt names a reason.
        "command_failed", "choice_not_selected", "menu_resolved_elsewhere", "back_not_completed",
        "load_interrupted", "load_declined", "start_not_completed", "context_jump_unsafe",
        "native_action_interrupted",
        # A drag that stopped after admission; its receipt states what ran.
        "drag_control_flow", "drag_callback_exception", "drag_external_link_returned", "drag_grab_lost", "pointer_taken_over",
        "drag_screen_blocked", "drag_widget_changed", "drag_endpoint_changed", "drag_group_unavailable",
        "drag_event_route_unproven", "drag_pointer_route_unproven", "drag_owner_unavailable",
        "drag_geometry_unavailable", "drag_has_no_role", "insensitive_drag_group",
        "unsupported_drag_widget", "unsupported_drag_group", "unsupported_drag_group_child",
        "unsupported_drag_child", "unsupported_drag_handle", "unsupported_drag_activation",
        "unsupported_drag_configuration", "drag_engine_unproven", "drag_engine_version_unproven",
        "drag_engine_source_changed", "drag_engine_initialization_failed",
        # A load, rollback or start retired the drag, the grab outlived
        # the release, or the drag's own observer faulted.
        "drag_load", "drag_rollback", "drag_start", "drag_release_not_taken", "drag_observer_failed",
    )},
    **{reason: "unconfirmed" for reason in (
        "adapter_no_result", "adapter_scope_ended", "click_outcome_unconfirmed",
        "click_render_unconfirmed", "debug_save_cleanup_failed", "drag_render_unconfirmed",
        "load_failed_label", "load_state_changed", "native_choice_interrupted",
        "native_setup_interrupted", "native_start_interrupted", "observation_preparation_failed",
        "receipt_rejected", "save_write_unconfirmed", "setup_external_link_returned",
        "outcome_unconfirmed", "result_unavailable", "input_outcome_unknown",
        "input_outcome_unverified", "shim_result_unconfirmed", "adapter_command_failed",
        "adapter_control_transfer", "click_scope_lost",
        # Its hover ran before the frame wait expired.
        "target_activation_frame_timeout",
        # A load retired before its restored frame, and a set batch
        # whose earlier entries applied before one failed.
        "load_superseded", "load_resume_point_missing", "settings_partly_applied",
        # A failed save whose files were restored after the game's
        # save callbacks ran.
        "save_failed_after_game_code",
        # The same, where the save folder cannot create a file without
        # possibly replacing one (no hard links), and overwrite was not given.
        "save_no_replace_unavailable",
        # A bare quick save rotated the older quick saves, then failed.
        "quick_save_rotated_unsaved",
        # The rotation itself failed before the game's save code ran.
        "quick_save_rotation_failed",
    )},
    **{reason: "diagnostic" for reason in (
        # A delivery_gap row for lines the game's fast skip passed.
        "fast_skip",
        "critical_queue_full", "delivery_rejected", "delivery_unconfirmed", "error_contract_missing",
        "ordered_worker_error", "unserializable_payload", "load", "rollback", "quit_requested",
        "process_exiting",
    )},
}


def reason_category(reason) -> str | None:
    """The table's category for *reason*; None for a reason it does not name."""
    return ACTION_REASON_CATEGORIES.get(reason) if isinstance(reason, str) else None


def reasons_in(category: str) -> frozenset:
    return frozenset(reason for reason, kind in ACTION_REASON_CATEGORIES.items() if kind == category)


CONTROL_DESCRIPTION_FIELDS = frozenset({"description", "tooltip", "group_description"})
EXTERNAL_LINK_RESULT_FIELDS = frozenset({"external_link_returned", "urls", "opened"})
TIMER_RESULT_FIELDS = frozenset({"timer_released"})

SHIM_INTERACTION_FIELDS = frozenset({
    "id", "display_label", "type", "disabled", "caption", "aliases", "source",
    "screen", "index", "annotation", "choice_index", "action_strs",
    "action_names", "promoted", "_suppress_pending_action",
    "original_label", "category", "wait_after_action",
    # "the click runs script" -- distinct from wait_after_action, which only
    # means "the UI rebuilds after this frame".  See the act settle policy.
    "story_entry", "is_selected", "binding_revision", "binding_support",
    "playback_control",
}) | INPUT_OPERATION_FIELDS | CONTROL_DESCRIPTION_FIELDS

SHIM_GAME_STATE_BUTTON_FIELDS = frozenset({
    "id", "label", "screen", "actions", "is_disabled", "index", "action_strs",
    "annotation", "_suppress_pending_action", "_category", "category",
    "is_selected", "playback_control",
}) | INPUT_OPERATION_FIELDS | CONTROL_DESCRIPTION_FIELDS

SHIM_REQUEST_BUTTON_FIELDS = frozenset({
    "id", "label", "actions", "action_strs", "screen", "annotation",
    "_suppress_pending_action",
}) | INPUT_OPERATION_FIELDS | CONTROL_DESCRIPTION_FIELDS

SHIM_REQUEST_CHOICE_FIELDS = frozenset({"id", "label"})

SHIM_CHOICE_REQUEST_PAYLOAD_FIELDS = frozenset({
    "choices", "full_items", "is_nvl", "inventory", "stats",
    "screen_buttons", "promoted_buttons", "interactions",
})

# Union of fields that can change target lookup or execution across canonical
# interactions and the pre/post-render fallback lists. Presentation-only shim
# fields such as annotation and category are deliberately absent.
ACTIONABLE_ITEM_FIELDS = frozenset({
    "id", "label", "display_label", "original_label", "description", "type", "disabled",
    "is_disabled", "caption", "is_caption", "aliases", "source", "screen",
    "index", "choice_index", "action_strs", "actions", "action_names",
    "promoted", "_suppress_pending_action", "wait_after_action",
    "story_entry", "binding_revision", "binding_support",
}) | INPUT_OPERATION_FIELDS

# Request identity is added separately from id/reissue provenance. These are
# the only request payload fields that can change how an act resolves.
ACTIONABLE_REQUEST_TARGET_FIELDS = frozenset({
    "interactions", "screen_buttons", "promoted_buttons", "choices",
})

ACTIONABLE_REQUEST_FIELDS = frozenset({"type"}) | (
    ACTIONABLE_REQUEST_TARGET_FIELDS
)


def screenshot_png(image):
    """Decode the screenshot wire format, or refuse before an HTTP response."""
    if not isinstance(image, str):
        raise ValueError('Screenshot image must be base64 PNG text.')
    try:
        raw = base64.b64decode(image, validate=True)
    except (ValueError, binascii.Error) as error:
        raise ValueError('Screenshot image must be valid base64.') from error
    if not raw.startswith(b'\x89PNG\r\n\x1a\n'):
        raise ValueError('Screenshot image must contain a PNG.')
    return raw


def shim_payload_error(payload: dict) -> str | None:
    """Validate reader-critical shapes before any event or request is stored.

    Unknown additive fields remain allowed. Choices and inventory retain their
    historical string-or-object rows; control rows and metadata are structured.
    """
    if not isinstance(payload, dict):
        return "Payload must be an object."
    if payload.get('type') == 'screenshot':
        try:
            screenshot_png(payload.get('image'))
        except ValueError as error:
            return str(error)
    for key in ("type", "request_id", "logical_request_id", "choice_request_id", "interaction_owner", "command", "id", "nonce"):
        if key in payload and payload[key] is not None and not isinstance(payload[key], str):
            return key + " must be text."
    if "awaited_screens" in payload and not (
            isinstance(payload["awaited_screens"], list)
            and all(isinstance(tag, str) for tag in payload["awaited_screens"])):
        return "awaited_screens must be a list of screen names."
    if payload.get("interaction_serial") is not None and type(payload["interaction_serial"]) is not int:
        return "interaction_serial must be a number."
    if "_text_follows" in payload and not (
            type(payload["_text_follows"]) in (int, float) and 0 < payload["_text_follows"] <= 5):
        return "_text_follows must be seconds above 0 and at most 5."
    if "type" in payload and not isinstance(payload["type"], str):
        return "type must be text."
    if payload.get("type") == "notification" and not isinstance(payload.get("text"), str):
        return "Notification text must be text."
    if "timer_released" in payload and (not isinstance(payload["timer_released"], str)
            or not payload["timer_released"] or len(payload["timer_released"]) > 128):
        return "Timer release requires its decision identity."
    if payload.get("type") == "timed_choice_elapsed" and (
            not isinstance(payload.get("timer_id"), str) or not payload["timer_id"]
            or len(payload["timer_id"]) > 128 or type(payload.get("released")) is not bool
            or type(payload.get("answer_pending", False)) is not bool):
        return "Timer expiration requires its decision identity and release status."
    for key in ("story_id", "extends", "append_text", "text_prefix", "text_suffix"):
        if key in payload and (not isinstance(payload[key], str)
                or payload.get("type") not in ("dialogue", "narration")):
            return key + " must be story text."
    if ("extends" in payload and (not payload.get("story_id") or not payload["extends"]
            or payload["extends"] == payload["story_id"])):
        return "Story extensions require distinct occurrence identities."
    if "append_text" in payload and "extends" not in payload:
        return "append_text requires an extension identity."
    if "overlay_texts" in payload and (not isinstance(payload["overlay_texts"], list)
            or any(not isinstance(text, str) for text in payload["overlay_texts"])):
        return "overlay_texts must be a list of text."
    if "external_link_returned" in payload:
        if (payload["external_link_returned"] is not True
                or payload.get("opened") is not False
                or not isinstance(payload.get("urls"), list) or not payload["urls"]
                or any(not isinstance(url, str) for url in payload["urls"])):
            return "A returned external link requires URL text and opened=false."
    if payload.get("operation") == "drag":
        error = drag_result_error(payload)
        if error:
            return error
    if "drag_readback" in payload:
        if not isinstance(payload["drag_readback"], dict):
            return "drag_readback must be an object."
        error = drag_result_error(payload["drag_readback"], readback=True)
        if error:
            return error
    if "adjustment_readback" in payload:
        readback = payload["adjustment_readback"]
        if (not isinstance(readback, dict)
                or set(readback) - {"control_id", "observed_value", "readback_status", "readback_reason"}
                or not isinstance(readback.get("control_id"), str)
                or not readback["control_id"].startswith("input:")
                or readback.get("readback_status") not in ("observed", "unavailable")
                or ("readback_reason" in readback and not isinstance(readback["readback_reason"], str))):
            return "Invalid adjustment_readback."
        value = readback.get("observed_value")
        if readback["readback_status"] == "observed":
            if type(value) not in (int, float) or not -1e300 < value < 1e300:
                return "Observed adjustment position must be a finite number."
        elif value is not None:
            return "Unavailable adjustment readback cannot report an observed position."
    if "input_controls" in payload:
        rows = payload["input_controls"]
        if not isinstance(rows, list):
            return "input_controls must be a list."
        seen = set()
        for row in rows:
            if (not isinstance(row, dict)
                    or not all(isinstance(row.get(key), str) for key in ("id", "label", "screen", "layer"))
                    or not row["id"].startswith("input:") or row["id"] in seen
                    or row.get("kind") not in ("bar", "key", "drag")
                    or not ((row.get("operations") == [] and row.get("availability") == "discovery_only")
                        or (row.get("kind") == "key" and row.get("operations") == ["act"]
                            and row.get("availability") == "operable" and row.get("routing") == "proven"
                            and row.get("screen_sensitive") is True)
                        or (row.get("kind") == "bar" and row.get("operations") == ["adjust"]
                            and row.get("availability") == "operable"
                            and row.get("screen_sensitive") is True
                            and row.get("units") == "adjustment_position"
                            and type(row.get("integer_range")) is bool
                            and all(key in row for key in ("value", "range", "step")))
                        or (row.get("kind") == "drag" and row.get("operations") in DRAG_ROLE_SETS
                            and row.get("availability") == "operable" and row.get("screen_sensitive") is True))
                    or any(key in row for key in ("index", "choice_index", "action", "actions", "enabled"))):
                return "Invalid input_controls row."
            seen.add(row["id"])
            for key in ("value", "range", "step"):
                if key in row and (type(row[key]) not in (int, float) or not -1e300 < row[key] < 1e300):
                    return "input_controls positions must be finite numbers."
            if row.get("operations") == ["adjust"] and (row["range"] <= 0 or row["step"] < 0):
                return "Adjustable input_controls require a positive range and nonnegative step."
    if "operator_policy" in payload:
        policy = payload["operator_policy"]
        if (not isinstance(policy, dict) or set(policy) - {"strict_action_bindings", "external_links"}
                or "strict_action_bindings" not in policy
                or type(policy["strict_action_bindings"]) is not bool):
            return "operator_policy requires boolean strict_action_bindings."
        if "external_links" in policy and policy["external_links"] not in ("return", "open"):
            return "operator_policy.external_links must be return or open."
    if "click_completed_nonce" in payload and (not isinstance(payload["click_completed_nonce"], str)
            or not payload["click_completed_nonce"]):
        return "click_completed_nonce must be nonempty text."
    if "click_render_pending" in payload and type(payload["click_render_pending"]) is not bool:
        return "click_render_pending must be boolean."
    if "drag_completed_nonce" in payload and (not isinstance(payload["drag_completed_nonce"], str)
            or not payload["drag_completed_nonce"]):
        return "drag_completed_nonce must be nonempty text."
    if "drag_render_pending" in payload and type(payload["drag_render_pending"]) is not bool:
        return "drag_render_pending must be boolean."
    for field in ("execution_applied", "observation_unconfirmed", "retry_safe", "choices_covered"):
        if field in payload and type(payload[field]) is not bool:
            return field + " must be boolean."
    if "binding_validation" in payload and payload["binding_validation"] not in ("matched", "unverified"):
        return "binding_validation must be matched or unverified."
    if "binding_counts" in payload:
        counts = payload["binding_counts"]
        allowed_counts = {"matched_executions", "unverified_executions", "binding_changed_refusals", "binding_unproven_refusals"}
        if (not isinstance(counts, dict) or any(key not in allowed_counts or type(value) is not int or value < 0
                                               for key, value in counts.items())):
            return "binding_counts must contain nonnegative integer binding outcome counts."
    for key in ("choices", "full_items", "interactions", "screen_buttons", "promoted_buttons", "buttons", "inventory"):
        if key not in payload:
            continue
        rows = payload[key]
        if not isinstance(rows, list):
            return f"{key} must be a list."
        allowed = (str, dict) if key in ("choices", "inventory") else (dict,)
        for row in rows:
            if not isinstance(row, allowed):
                return f"Invalid row in {key}."
            if isinstance(row, dict):
                if "operations" in row and row["operations"] not in ([], ["act"], ["adjust"], *DRAG_ROLE_SETS):
                    return f"{key}.operations must declare one supported operation."
                if row.get("operations") in DRAG_ROLE_SETS:
                    if not _drag_control_id(row.get("control_id")) or row.get("type") not in (None, "drag"):
                        return f"{key} drag roles require a drag control id."
                if row.get("operations") == ["adjust"]:
                    if (row.get("units") != "adjustment_position"
                            or type(row.get("integer_range")) is not bool
                            or not isinstance(row.get("control_id"), str)
                            or not row["control_id"].startswith("input:")):
                        return f"{key} adjustable rows require position units and a control id."
                    if any(type(row.get(field)) not in (int, float)
                           or not -1e300 < row[field] < 1e300 for field in ("value", "range", "step")):
                        return f"{key} adjustment positions must be finite numbers."
                    if row["range"] <= 0 or row["step"] < 0:
                        return f"{key} adjustment range must be positive and step nonnegative."
                for field in ("id", "label", "display_label", "screen", "source", "type", "annotation", "category", "_category",
                              "description", "tooltip", "group_description"):
                    if field in row and (row[field] is not None or field == "screen") and not isinstance(row[field], str):
                        return f"{key}.{field} must be text."
                for field in ("index", "choice_index"):
                    if row.get(field) is not None and type(row[field]) is not int:
                        return f"{key}.{field} must be an integer."
                if "binding_revision" in row and (type(row["binding_revision"]) is not int or row["binding_revision"] <= 0):
                    return f"{key}.binding_revision must be a positive integer."
                if row.get("playback_control", True) is not True:
                    return f"{key}.playback_control must be true when present."
                if "binding_support" in row and row["binding_support"] not in ("snapshot", "identity_only"):
                    return f"{key}.binding_support must be snapshot or identity_only."
                for field in ("actions", "action_strs", "action_names", "aliases"):
                    if field in row and (not isinstance(row[field], list)
                            or not all(isinstance(value, str) for value in row[field])):
                        return f"{key}.{field} must be a list of text."
    for key in ("modal_overlay_screens", "overlay_screens", "overlay_retained_screens", "screen_texts", "texts", "snapshot_texts"):
        if key in payload and (not isinstance(payload[key], list)
                or not all(isinstance(value, str) for value in payload[key])):
            return f"{key} must be a list of text."
    for key in ("stats", "button_categories", "info_blocks", "screen_names", "overlay_texts_by_screen", "modal_texts_by_screen", "overlay_generations"):
        if key in payload and not isinstance(payload[key], dict):
            return f"{key} must be an object."
    for key, metadata in (payload.get("button_categories") or {}).items():
        if (not isinstance(metadata, dict)
                or not isinstance(metadata.get("header", key), str)
                or not isinstance(metadata.get("compact", False), bool)):
            return "button_categories entries require a text header and boolean compact."
        if metadata.get("collapse", "open") not in ("open", "closed", "never"):
            return "button_categories collapse must be open, closed or never."
    for key, metadata in (payload.get("info_blocks") or {}).items():
        if (not isinstance(metadata, dict) or not isinstance(metadata.get("header"), str)
                or not isinstance(metadata.get("parent", ""), str)
                or type(metadata.get("order", 0)) is not int
                or not isinstance(metadata.get("keys", []), list)
                or not all(isinstance(value, str) for value in metadata.get("keys", []))
                or not isinstance(metadata.get("labels", {}), dict)
                or not all(isinstance(value, str) for value in metadata.get("labels", {}).values())):
            return "info_blocks entries require a text header, text keys and text labels."
        if metadata.get("collapse", "open") not in ("open", "closed"):
            return "info_blocks collapse must be open or closed."
    for key in ("overlay_texts_by_screen", "modal_texts_by_screen"):
        for texts in (payload.get(key) or {}).values():
            if not isinstance(texts, list) or not all(isinstance(value, str) for value in texts):
                return f"{key} entries must be lists of text."
    # A load_ready or back receipt carries the restored frame; its screen is
    # applied as current, so it gets the same row checks as a posted one.
    for key in ("game_state", "pending_request", "screen_content"):
        nested = payload.get(key)
        if nested is not None:
            if not isinstance(nested, dict):
                return f"{key} must be an object."
            error = shim_payload_error(nested)
            if error:
                return error
    return None
