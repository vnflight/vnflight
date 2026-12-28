"""Shared tool handlers for vnflight MCP servers.

This module contains the core logic for each game tool (wait, act,
screenshot, state, etc.).  The vnflight MCP server and CLI use these
handlers; a custom integration can reuse them, extending behaviour
through hooks.

Internal call deadlines and issue times use time.monotonic() throughout the
frontends, hooks, lane and client. They never cross a process or wire boundary;
wire expiries and persisted timestamps use epoch time instead.

Usage::

    ctx = HandlerContext(client)
    ctx.hooks.format_screenshot = my_downscaler
    result = handle_tool(ctx, "wait", {"timeout": 60})
"""

from __future__ import annotations

from typing import List, Set

from .call_scope import cancellation_requested
from .action_outcome import DELIVERY_NOT_SENT, refusal
from .render_text import display_number, render_game_label, render_game_text
from .delivery_ownership import (_VISIBLE_STORY_EVENT_TYPES, _DECISION_EVENT_TYPES,
                                 _PREFETCH_BOOKKEEPING_EVENT_TYPES, ActionDeliveryOwnership,
                                 row_shown_in_story_order)
from .decision import DecisionRef, decision_interactions, decision_still_valid
from .save_names import _save_slot_from_display_name
from .action_outcome import _session_ended_text
from .action_surface import auto_reading_line, playback_in_progress, line_awaits_click, line_held_by_playback, playback_shortcut, request_decision_id, selectable_row
from .shim_schema import ADJUSTMENT_RESULT_FIELDS, DRAG_RESULT_FIELDS, EXTERNAL_LINK_RESULT_FIELDS, TIMER_RESULT_FIELDS, transport_health
from .presentation import (presentation_value, presentation_snapshot, presentation_decision,
                           set_presentation, copy_presentation, clear_presentation)
from .presented_table import (_pending_request_id, _formatted_pending_labels, _displayed_pending_labels,
    _COMPOSING_ACT_RESPONSE, _COMPOSING_PUBLIC_RESPONSE, AWAITING_SUCCESSOR,
                              HeldRead, KEEP_BINDING, UNBOUND_NUMBERS_GUIDANCE, clear_binding, mark_epoch,
                              private_read, publish, PresentedTable, read_table, rendered_binding,
                              reply_kind, retry_number, same_row, sections_table, set_binding, shown_fence,
                              shown_target_current, table_record, unbound_menu_labels)

import contextlib
import functools
import hashlib
import inspect
import json
import os
import re
import threading
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from .act_settle import (
    navigation_receipt_completed, drag_receipt_completed, _ACT_POST_ACTION_MIN_WAIT_FLOOR,
    _ACT_SETTLE_CONTINUE, _ACT_PRE_GAMEPLAY_WAIT_SECONDS, _ACT_SETTLE_HANDBACK_POLL_CHUNK_SECONDS,
    _ACT_SETTLE_POLL_CHUNK_SECONDS, _ACT_SETTLE_QUIET_SECONDS, ACT_STORY_PAUSE_SECONDS,
    _ACT_SETTLE_STORY_HANDBACK, act_story_handback_hint, note_wait_again, _ACT_STORY_HANDBACK_SECONDS,
    CALL_BUDGET_SECONDS, WAIT_IDLE_SECONDS, STORY_CAP_SECONDS, STORY_READ_SECONDS,
    STORY_COMPOSITION_SECONDS, story_handback_seconds, _STORY_ENTRY_LABELS, _ActSettleEvidence,
    _act_settle_deadline, _act_settle_positive_verdict, _act_settle_verdict, _mark_act_story_continues,
    _post_action_sample_is_after,
)
from .client import (
    _save_preflight_refusal, _command_observation_unavailable, unclaimed_reservation_error,
    actionable_state_snapshot, actionable_snapshots_equivalent, drain_stale_pending_request,
)
from .lib import (
    OPERATOR_SETTING_REASONS, LAUNCH_AUTO_ADVANCE_REASON, playback_profile_settings,
    BRIDGE_READINESS_TIMEOUT_S, _load_config, _single_file_artifact,
    _validated_setting_application_receipt,
)
from .lifecycle import has_actionable_screen_buttons, item_is_disabled
from .presentation import (
    _join_story_text, render_sections, section_identities, merge_story_rows, is_story_progress,
    public_story_rows,
)
from .format import (
    DECISION_FIELDS, SCREEN_FIELDS, build_wait_data, _inventory_unchanged_snapshot,
    _is_restored_inventory, automatic_scene_hint, discovery_wait_suffix, names_tool, tool_ref,
    format_wait_text, format_event, build_state_data, prompt_screens, format_state_text,
    format_pending_text, categorize_buttons, button_label_for_display_index, _button_is_disabled,
    _resolve_label_interaction, _normalize_interaction_disabled, resolve_with_shown_choices,
    choice_label_for_display, pending_interaction_label, pending_numbered_choice_count,
    numbered_button_count, _declared_modal_overlay_tags, modal_overlay_panel_name,
    _is_suppressed_pending_choice, _normalize_label, _pending_from_choice_interactions,
)
from .overlay_presentation import (
    OverlayPresentationState, _ACTIVE_PRESENTATION_INVOCATION, _OVERLAY_DELIVERIES_KEY,
    _SCREEN_TEXT_BEFORE_STORY_KEY, _STORY_RENDER_SECTIONS_KEY, _book_drained_overlay_events,
    _carry_overlay_deliveries_into, _claim_prefetched_screen_text_snapshot,
    _drop_rendered_screen_occurrence_events, _game_state_proves_overlay_closed, _get_screen,
    _merge_overlay_delivery_records, _merge_passive_overlay_text,
    _merge_story_render_sections_by_bridge_sequence, _order_overlay_deliveries_by_sections,
    _overlay_delivery_records, _render_overlay_deliveries, _passive_overlay_delta,
    _passive_overlay_rows, _passive_overlay_rows_by_screen, _render_story_section_plan,
    _render_value_text, _reset_timeline_context, _screen_has_choice_buttons, _story_render_sections,
)
from .presentation_lane import (
    _PresentationSuperseded, _preemptible_on_events, presentation_wait, run_presentation_transition,
    run_public_tool,
)
from .settle import (
    STORY_READ, StoryWindow, WaitStoryHandback, _ActSettleObserver, _SKIP_SAMPLE,
    _STORY_TRANSITION_DRAIN_CHUNK_SECONDS, _action_surface_changed, _auto_advance_off,
    _automatic_passage_frame, _before_first_line, _button_action_is_story_entry,
    _button_runs_start_action, _call_with_timeout, _clamp_chunk_to_handback,
    _click_render_receipt_completed, _completed_image_click, _delivered_rollback_hold,
    _has_actionable_rendered_state, _is_story_decision_button, _line_awaits_click,
    _line_held_for_click, _meaningful_rendered_output, _only_menu_shortcut,
    _owned_passage_continues, _pending_auto_advancing, _playback_status,
    _rendered_choice_labels, _rendered_game_controls, _rendered_has_script_story,
    _rendered_has_story_text, _rendered_successor_controls, _rendered_surface_left_pre_act_screen,
    _rendered_text_follows, _story_tail_has_boundary, _story_transition_drain_deadline,
    _story_transition_idle_deadline, _story_transition_wait_params, _visible_output_signature,
    build_initial_action_wait_plan, button_labels, clamp_followup_timeout,
    classify_final_button_state_probe, classify_post_verdict_followups, classify_scoped_wait_outcome,
    is_single_enter_screen, poll_preserving_events, rendered_action_surface_signature, rendered_ended,
    rendered_state_signature, screen_signature, should_adopt_button_probe_render,
    wait_for_stable_change, wait_reached_stop,
)
from .act_resolution import (
    _act_sameness, _act_target_mode, _act_target_mode_error, _all_options_disabled_hint,
    _ambiguous_act_target_refusal, _button_label_for_rendered_index,
    _choice_label_for_rendered_index, _coerce_bool, _control_operation_refusal,
    _digit_target_refusal, _disabled_options_state, _game_menu_page_note,
    _modal_overlay_hidden_label_refusal, _nothing_actionable_before_act, _nothing_numbered_refusal,
    _numbered_choice_labels, _open_panel_note, _seen_numbered_follow,
    _target_looks_like_auto_continue, _target_was_visible_before_act,
    _target_was_visible_in_snapshot, decide_numeric_act_binding, detect_timeline_start_action,
    parse_initial_act_selector, resolve_drag_endpoints, resolve_label_act_target,
    resolve_numeric_act_target, validate_pre_act_state_read,
)
from .wait_reconcile import (
    _ACTION_VERDICT_KEYS, _GAME_MENU_PAGE_SCREENS, _SCRIPT_STORY_MARKER, _TITLE_WAIT_PREFIX,
    _TRANSACTION_PROMOTED_KEYS, _TRANSACTION_RESULT_RECOVERY_KEYS, _WITHHELD_DECISION_FIELDS,
    _add_title_guidance, _adopt_render, _adopt_render_keeping_story, _apply_landing_status,
    _apply_transaction_to_output, _attach_landing_cursor, _build_current_decision_data,
    _build_decision_state_data, _carry_delivery_gaps, _clear_input_confirm_alarm_after_progress,
    _clear_stale_screen_text_for_current_decision, _complete_story_sections, _consumed_status,
    _declared_modal_panels, _drop_auto_taken_scene_row, _drop_landing_hold, _has_open_menu_page,
    _is_own_hook_row, _keep_rejected_render_occurrences, _landing_screen_gone, _late_hook_receipt,
    _late_input_confirmation, _merge_decision_data, _merge_followup_story_sections,
    _merge_status_output, _merged_command_results, _merged_occurrences,
    _modal_panel_screen_is_stale, _normalize_terminal_act_result, _pending_id_from_data,
    _reconcile_readback_fields, _reconcile_status_stats_with_current,
    _rendered_transcript_entries, _result_carries_script_story, _rewind_outcome_message,
    _same_observation, _set_command_results, _split_earlier_action, _state_landing_outcome,
    _strip_live_surface, _suppress_resolved_synthetic_choice, _suppress_title_return_store_resets,
    _surface_external_link_uncertainty, _surface_transport_suspension, _title_wait_hint,
    _transaction_from_result, _transaction_view, _transcript_event_cursor, _with_input_guidance,
    apply_drop_auto_taken_from_act_result, build_rewind_landing_render, collect_data_auto_taken_labels,
    compute_late_transcript_anchor_seq, decide_settle_render_story_retention,
    decide_unnamed_pending_merge, filter_already_rescued_events, finalize_rewind_landing_reply,
    resolve_closed_stream_process, rewind_landing_unread_note, select_late_transcript_candidates,
    should_forget_auto_taken_at_decision, story_landed_note, trim_rescued_transcript_seqs,
)
from .read_handlers import (
    GameClient,
    Hooks,
    HandlerContext,
    _reconcile_applied_timeline_jump,
    _latest_fresh_timeline_boundary,
    _timeline_boundary_action_owners,
    _observe_timeline_boundaries,
    _remember_delivered_actionable_screen,
    _ordinary_screen_presentation_signature,
    _rendered_screen_text_blob,
    _record_ordinary_screen_presentation,
    _story_row_delivered,
    _decision_prefix_delivered,
    _withhold_unread_decision,
    _auto_taken_labels,
    _CLOSING_LINE_TYPES,
    _closing_lines_unread,
    _closure_note,
    _main_menu_page_texts,
    _private_state_read,
    handle_sections,
    _unread_story_ahead,
    handle_info,
    _bridge_unavailable_reply,
    _unclaimed_reservation_result,
    _read_raw_state,
    handle_state,
    _TRANSCRIPT_RETENTION_LIMIT,
    _recent_transcript_entries,
    recent_transcript_window,
    _transcript_read_error,
    handle_transcript,
    _RECEIPT_PREFIX_READ_BYTES,
    _read_receipt_prefix_rows,
    _name_input_hook_rows,
    _transport_timeout_before_submission,
    _command_nonce_argument_error,
    _run_transport_bounded_command,
    _release_rewind_hold,
)
from .wait_handlers import (
    _refresh_single_enter_screen,
    _latest_pending_request_event,
    _ensure_empty_scoped_wait_receipt,
    _withheld_decision_hint,
    _ensure_withheld_decision_hint,
    _STORY_READ,
    _StoryWindow,
    _WaitStoryHandback,
    _timeout_argument_error,
    _act_receipt_did_not_run,
    _release_unrun_act_mark,
    handle_wait,
    _number_title_hint,
    _merge_late_transcript_events,
    _drop_already_rescued_transcript_events,
    _mark_closing_from_state,
    _replace_stale_pending_from_state,
    _bind_current_decision,
    _present_read,
    _merge_current_decision,
    _drop_auto_taken_from_act_result,
    _forget_auto_taken_at_decision,
    _MODAL_PANEL_SCREEN_POLL_SECONDS,
    _MODAL_PANEL_SCREEN_POLL_INTERVAL,
    _refresh_modal_panel_screen,
    _remember_stream_process,
    _merge_newer_render,
    _judge_act_settle,
    _advance_hint,
    _drain_story_gap_after_choice_action,
    _receipt_renderable,
    _mark_rendered_receipt,
    _result_succeeded,
    _mark_story_only_act_result_continues,
    _mark_story_continuation,
    _wait_ref,
    _settling_warning,
    _applied_settling_warning,
    _note_superseded_action,
    _TIMEOUT_WARNINGS,
    _choose_wait_guidance,
    _plain_wait_hint,
    _plain_settling_continuation,
    _successor_shown,
    _ensure_transaction_recovery_guidance,
    _with_act_receipt_number,
)
from .act_handlers import (
    _TRANSIENT_ACT_RECOVERY_WAIT_CAP,
    _ACT_APPLY_PROBE_SECONDS,
    _ACT_APPLY_PROBE_POLL_SECONDS,
    _TRANSACTION_BOOKKEEPING_KEYS,
    _act_advances_rewind,
    _drop_unreachable_controls,
    _finish_stream_reply,
    _reservation_ended_refusal,
    _adopt_settle_render,
    _act_interrupt_requested,
    _stop_bridge_unreachable_act,
    _stop_failed_or_preempted_act,
    _settle_act_until_verdict,
    _drain_story_entry_wait_after_action,
    _renpy_exception_anomaly,
    _append_renpy_exception_hint_on_failed_act,
    _button_action_uses_wait_path,
    _button_action_is_screen_only,
    _STORY_ENTRY_ACTIONS,
    _ACT_TARGET_MISSING_PROSE,
    _act_failure_reason_is,
    _transient_act_error,
    _call_transactional_act,
    _act_invocation_from_params,
    _fail_act_with_no_pending,
    _recover_failed_act_after_advance,
    _retry_failed_act_after_resync,
    _run_resync_for_act_retry,
    _client_event_counter,
    _state_signature,
    _drop_nested_screen,
    _bind_returned_pending,
    _adopt_live_decision,
    _UNNAMED_MENU_READ_MIN_SECONDS,
    _bind_unnamed_rendered_menu,
    decision_seq,
    _queued_row_invisible,
    queued_rows_precede_decision,
    _show_queued_story_before_decision,
    _story_window,
    _configured_values,
    _clear_settling_warning_for_actionable_decision,
    finalize_act_presentation,
    _unconfirmed_submission_warning,
    _drain_stale_pending_followup,
    _drain_same_pending_after_choice,
    _probe_act_resolution,
    _predicted_act_resolution,
    _wait_for_rendered_state_change,
    _settle_state_after_screen_action,
    _screen_action_landed,
    _settle_wait_after_action,
    _PostActSettleContext,
    _mark_scene_unchanged_after_settle,
    _ADMISSION_WAIT_CAP_SECONDS,
    _ADMISSION_POLL_INTERVAL_SECONDS,
    _act_result_timeout,
    _remaining_act_result_timeout,
    _returned_decision_is_actionable,
    _mark_act_result_timeout,
    _act_preflight_timeout_result,
    _merge_probed_transaction,
    _await_act_admission,
    _settle_after_successful_act,
    _remaining_story_pause,
    _read_caption_at_story_window,
    _withhold_act_decision_behind_unread_story,
    _reply_offers_controls,
    _note_story_left_open,
    _drain_trailing_story_before_decision,
    _refresh_missing_screen_text_from_state,
    _ActCall,
    _read_pre_act_surface,
    _resolve_drag_pair,
    _resolve_act_target,
    _snapshot_pre_act_sequence,
    _bind_numeric_act_target,
    _submit_act,
    _settle_drag_after_submission,
    _settle_act_after_submission,
    _drain_previous_action_before_act,
    _annotate_binding_support_refusal,
    handle_act,
    _ACT_PRE_SUBMISSION_REFUSALS,
    _ACT_RETRY_BACKOFF_S,
    _ACT_DRAIN_PREVIOUS_S,
    _ACT_RETRY_MIN_REMAINING_S,
    _act_retry_setting,
    _ACT_CONSUMED_DELIVERY_KEYS,
    _agent_facing_lifecycle,
    _consumed_delivery,
    _act_retryable_refusal,
    _act_attempt_record,
    _act_with_auto_retry,
    handle_drag,
    handle_adjust,
    _handle_act_composed,
    _handle_act_pipeline,
    _live_decision_lead_up_unread,
    _act_result_after_takeover,
    _recover_numeric_act_during_autoadvance,
    _ACT_REFUSAL_CAPTURE,
)
from .lifecycle_handlers import (
    _bridge_args,
    _other_copies_note,
    _run_readonly_command,
    _save_time_text,
    _unconfirmed_launch_identity,
    handle_games,
    handle_inspect,
    handle_launch,
    handle_progress,
    handle_recover_transport,
    handle_save_scan,
    handle_saves,
    handle_set_act_wait,
    handle_set_profile,
    handle_stop,
    _LAUNCH_SETUP_RESERVE_S,
    _LAUNCH_STARTUP_RESERVE_S,
    _launch_startup_reserve,
    _LAUNCH_PARENT_HEADROOM_S,
    _LAUNCH_ADVERTISED_HEADROOM_S,
    launch_timeout_limit,
    _LAUNCHER_DEFAULT_CONNECT_S,
    _cli_invocation,
    _credential_child_environment,
    _run_cli,
)
from .navigation_handlers import (
    REWIND_LANDING_TIMEOUT,
    _INPUT_HOOK_TEXTS_KEPT,
    _deliver_rewind_landing,
    _handle_story_navigation_command,
    _kept_rewind_landing,
    _navigation_state,
    _preserve_late_post_input_events,
    _read_rewind_landing,
    _recover_advance_menu_race,
    _remember_input_hook_text,
    _render_rewind_landing,
    _reply_deadline,
    _run_after_input_text_hook,
    _settle_after_input_text_hook_action,
    _slot_argument_refusal,
    _undelivered_story_count,
    _validate_load_arguments,
    _validate_slot_argument,
    _validate_slot_command_arguments,
    handle_advance,
    handle_auto_skip,
    handle_back_all,
    handle_input_text,
    handle_load,
    handle_replay,
    handle_rewind,
    handle_save,
    handle_screenshot,
    render_tool_result_text,
    _input_resolved_by_agent,
    _input_prompt_preflight,
    _BACK_ALL_MAX_STEPS,
    _BACK_ALL_SETTLE_S,
    _BACK_ALL_VERDICT,
    _BACK_ALL_STOP_LINE,
    _classify_back_all_step,
)


# ---------------------------------------------------------------------------
# Client protocol — anything with BridgeClient-like methods
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Hooks
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Handler context
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------

def strip_internal_result_fields(result: dict) -> dict:
    """Remove diagnostic/private keys from agent-facing tool output."""
    def scrub(value: Any, *, response_envelope: bool = False,
              story_row: bool = False) -> Any:
        if isinstance(value, dict):
            if "controls" in value and "_data" in value:
                from .format import presented_controls
                value = dict(value, controls=presented_controls(value.get("_data") or {}, value))
            return {
                k: ([scrub(item, story_row=True) for item in v]
                    if response_envelope and k == "story" and isinstance(v, list)
                    else scrub(v, response_envelope=response_envelope and k == "wait"))
                for k, v in value.items()
                if (not k.startswith("_") or k == "_footer")
                # JSON story identities remain available during composition
                # and follow-up deduplication; only the public copy hides them.
                and not (story_row and k in (
                    "overlay_delivery_id", "passive_overlay_snapshot"))
            }
        if isinstance(value, list):
            return [scrub(item) for item in value]
        return value

    # Act/input/settle producers embed rendered follow-ups under "wait".
    # Other descendants are game data, even when their keys happen to be
    # "story" or "wait"; their non-private fields must remain intact.
    return scrub(result, response_envelope=True)


        # A mismatch: the visible response and the live decision cannot
        # safely be joined, so the binding stays on what the reply showed.
        # (The read itself never moves it.)


# _post_action_min_wait (3 s plain button / 5 s choice / 8 s wait-after-action
# or story entry) lived here.  It was a May-2026 stand-in for "the post-action
# scrape has landed", from before events carried provenance, and it is now E2
# in the settle policy: a game_state sample the shim stamped after this act.
# All that survives is _ACT_POST_ACTION_MIN_WAIT_FLOOR.


def handle_back(ctx: HandlerContext, params: dict) -> dict:
    """Close the current overlay/modal screen; does not move dialogue history."""
    result = _handle_story_navigation_command(
        ctx,
        params,
        tool_name="back",
        command_name="back",
    )
    if (_result_succeeded(result) and result.get("presentation_ready") is True
            and isinstance(result.get("screen_content"), dict)
            and isinstance(result.get("game_state"), dict)
            and "pending_request" in result):
        # The receipt carries the exact post-native frame the bridge applied.
        # Render and bind it without a later read racing a different screen.
        raw = {"screen": result["screen_content"], "game_state": result["game_state"],
               "pending_request": result["pending_request"],
               "context": result.get("context") or {},
               "instance_id": result.get("instance_id"),
               "reset_generation": result.get("reset_generation"),
               "timeline_boundary": result.get("timeline_boundary"),
               "restoration": result.get("restoration"),
               "_presentation_seq": result.get("_seq"),
               "decision": result.get("decision")}
        observe = getattr(ctx.client, "_observe_instance", None)
        # A receipt without a boundary is a presentation, not an authoritative
        # stream reset. A later full state read can establish the new cursor.
        generation = getattr(ctx.client, "_instance_reset_generation", None)
        if callable(observe) and (generation == raw["reset_generation"]
                                  or raw["timeline_boundary"] or raw["restoration"]):
            observe(raw)
        data = _build_decision_state_data(raw)
        if ctx.hooks.after_state:
            data = ctx.hooks.after_state(data)
        _read_receipt_prefix_rows(ctx, raw)
        _withhold_unread_decision(ctx, raw, data)
        if data.get('unread_story'):
            # MCP serializes the receipt as well as its formatted view. Keep
            # outcome evidence, but do not leak the withheld controls there.
            result = dict(result)
            for key in ('pending_request', 'game_state', 'screen_content', 'decision'):
                result.pop(key, None)
            result['presentation_withheld'] = True
        # The screen after closing a panel, with the same one-line footer act
        # and wait show: the full stats dict (hidden variables included) and
        # inventory list belong to state, not to back.
        current = format_state_text(data, verbose=True, fmt=params.get("format", ctx.output_format),
                                    anomalies=ctx.anomaly_visibility, footer_only=True)
        current["_data"] = data
        _merge_newer_render(result, current, keep_story=False)
        _remember_delivered_actionable_screen(ctx, result, raw["screen"])
        publish(ctx, result, kind="read")
    return result


# ---------------------------------------------------------------------------
# Lifecycle handlers (launch, stop, games, set_profile)
# ---------------------------------------------------------------------------


def handle_command(ctx: HandlerContext, params: dict) -> dict:
    """Send a generic game command."""
    name = params.get("name")
    if not isinstance(name, str) or not name.strip():
        return refusal("invalid_arguments", "Missing 'name' parameter")
    args = params.get("args", {})
    if name in {'save', 'load'}:
        refused = _validate_slot_command_arguments(args, name, internal=False)
        if refused is not None:
            return refused
    if not isinstance(args, dict):
        return refusal("invalid_arguments", "Command args must be an object.")
    args = dict(args) if isinstance(args, dict) else {}
    args.pop("_deadline", None)
    reserved = sorted(key for key in args
                      if key in {"self", "ctx", "params", "command_name", "cmd_name"} or str(key).startswith("_"))
    if reserved:
        return refusal("invalid_arguments",
                       "Command argument name(s) reserved by vnflight: {}".format(", ".join(reserved)),
                       command=name)
    if name in {"save", "load", "rewind"}:
        # Raw commands share the named handler's timeline and delivery rules.
        # Only the outer call selects the format that the frontend will render.
        forwarded = dict(args)
        forwarded.pop("format", None)
        for key, value in params.items():
            if key in ("command_nonce", "format") or str(key).startswith("_"):
                forwarded[key] = value
        handler = {"save": handle_save, "load": handle_load, "rewind": handle_rewind}[name]
        return handler(ctx, forwarded)
    return _run_transport_bounded_command(ctx, name, params, **args)


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------

_HANDLERS: dict[str, Callable[[HandlerContext, dict], dict]] = {
    # Gameplay.
    "wait": handle_wait,
    "act": handle_act,
    "adjust": handle_adjust,
    "drag": handle_drag,
    "input_text": handle_input_text,
    "screenshot": handle_screenshot,
    "state": handle_state,
    "transcript": handle_transcript,
    "back": handle_back,
    "back_all": handle_back_all,
    "advance": handle_advance,
    "rewind": handle_rewind,
    "replay": handle_replay,
    "save": handle_save,
    "saves": handle_saves,
    "load": handle_load,
    "auto_skip": handle_auto_skip,
    "set_act_wait": handle_set_act_wait,
    "sections": handle_sections,
    "info": handle_info,
    # Lifecycle.
    "launch": handle_launch,
    "stop": handle_stop,
    "games": handle_games,
    "set_profile": handle_set_profile,
    # Debug.
    "inspect": handle_inspect,
    "command": handle_command,
    "progress": handle_progress,
    "recover_transport": handle_recover_transport,
    "save_scan": handle_save_scan,
}


def handle_tool(ctx: HandlerContext, name: str, params: dict, *, admission_check=None) -> dict:
    """Dispatch one public tool call under a presentation ownership scope."""
    from .action_outcome import finalize_action_result
    if isinstance(params, dict):
        fmt = params.get("format")
        if fmt is None:
            fmt = getattr(ctx, "output_format", "text")
        # Handlers compose text, quiet or json (debug is json's full
        # envelope). Any other value would deliver rows no reply renders.
        from .result_json import handler_format
        normalized = handler_format(fmt)
        if normalized not in ("text", "quiet", "json"):
            return finalize_action_result(refusal(
                "invalid_argument", "Invalid format; use text, quiet, json or debug.", _tool_error=True))
        if "format" in params or normalized != fmt:
            params = dict(params, format=normalized)
    result = _dispatch_tool(ctx, name, params, admission_check=admission_check)
    if name in ("act", "wait", "advance", "back", "back_all", "load"):
        _name_menu_page_controls(ctx, result)
    return finalize_action_result(result)


def _name_menu_page_controls(ctx: HandlerContext, result: object) -> None:
    """On a game-menu page, point at its controls, not at wait or advance.

    Previously, after `act history` in game or `act Load` at the title the
    reply said "No choice yet; call wait()", and a numeric act there said to
    use wait or advance; the page waits for one of its controls or back(),
    and advance is refused there. Only when one of those notes is about to
    be shown and a listed button sits on a game-menu screen (a cheap signal
    already in the reply: an in-game HUD never pays), one read of the live
    context confirms the page; it changes no client state.
    """
    from .act_settle import act_story_handback_hint
    if not isinstance(result, dict):
        return
    hint = act_story_handback_hint()
    warning = result.get("warning") if isinstance(result.get("warning"), str) else ""
    if hint not in warning:
        return
    rows = (result.get("_data") or {}).get("buttons") or ()
    if not any(isinstance(row, dict) and str(row.get("screen") or "") in _GAME_MENU_PAGE_SCREENS
               for row in rows):
        return
    try:
        code, raw = ctx.client._get("/context", timeout=1.0)
    except Exception:
        return
    if code != 200 or not isinstance(raw, dict) or (raw.get("context") or {}).get("context") != "game_menu":
        return
    note = _game_menu_page_note()
    # The page's own note may already be there: say it once.
    result["warning"] = " ".join(warning.replace(hint, "" if note in warning else note).split())


_REFUSAL_LOG_TOOLS = frozenset({"act", "drag", "adjust", "input_text"})


def _record_refusal_evidence(ctx: HandlerContext, name: str, arguments, capture: dict, result) -> None:
    """Build the immutable record now; a background writer stores it."""
    try:
        from .action_outcome import finalize_action_result
        from .format import presented_controls
        from .refusal_log import record_refusal
        preread = capture.get("preread")
        current = None
        if preread is not None:
            current = dict(controls=presented_controls(*preread),
                           decision=presentation_decision(preread[0]))
        record_refusal(ctx.client, name, arguments if isinstance(arguments, dict) else {},
                       capture.get("shown"), finalize_action_result(result), current=current)
    except Exception:
        pass  # diagnostics never alter an action result


# Arguments the MCP schema takes as a string or an integer.
_INTEGER_SELECTOR_ARGUMENTS = {
    "act": ("target",), "adjust": ("target",), "drag": ("source", "target"),
    "save": ("slot",), "load": ("slot",),
}


def _dispatch_tool(ctx: HandlerContext, name: str, params: dict, *, admission_check=None) -> dict:
    if not isinstance(params, dict):
        return refusal('invalid_arguments', 'Tool arguments must be an object.')
    invalid = _command_nonce_argument_error(params)
    if invalid is not None:
        return invalid
    # Checked before anything is sent: an act with timeout=inf once ran in
    # the game and then reported itself as not sent.
    if name in {'wait', 'input_text', 'act', 'adjust', 'drag'}:
        invalid = _timeout_argument_error(params)
        if invalid is not None:
            return invalid
    if name == 'command' and (not isinstance(params.get('name'), str) or not params['name'].strip()
                              or not isinstance(params.get('args', {}), dict)):
        return refusal('invalid_arguments', 'Command requires a nonempty name and object args.')
    if name == 'command' and params['name'] in {'save', 'load'}:
        # The named tool's integer-to-text selector rule (save(slot=3) is "3").
        raw_args = params.get('args', {})
        selectors = [key for key in _INTEGER_SELECTOR_ARGUMENTS.get(params['name'], ())
                     if type(raw_args.get(key)) is int]
        if selectors:
            params = dict(params, args=dict(raw_args, **{key: str(raw_args[key]) for key in selectors}))
        invalid = _validate_slot_command_arguments(params.get('args', {}), params['name'], internal=False)
        if invalid is not None:
            return invalid
    handler = _HANDLERS.get(name)
    if not handler:
        return refusal("unknown_tool", f"Unknown tool: {name}")
    if name == 'state':
        # One reply shape: the screen and the status line. ``brief`` is a
        # composition option of internal state reads, not the tool's.
        params = {key: value for key, value in params.items() if key != 'brief'}
    # A composite command (load --wait, cmd ... --wait, back_all --wait, ...)
    # shows the screen once, in the wait that follows its action: an applied
    # action's reply then carries no screen and binds or delivers nothing.
    screen_deferred = bool(params.get('_screen_deferred'))
    if name != "advance" and '_screen_deferred' in params:
        params = {key: value for key, value in params.items() if key != '_screen_deferred'}
    if name == "wait":
        params = dict(params, _public_wait=True)
        if params.get("timeout") is None:
            params["timeout"] = CALL_BUDGET_SECONDS - 10.0
    selectors = _INTEGER_SELECTOR_ARGUMENTS.get(name, ())
    if any(type(params.get(key)) is int for key in selectors):
        # An integer is its digit string (save(slot=3) is slot "3"): one text
        # form from here on, so act(target=3) resolves exactly as "3" does on
        # every frontend, including the by="auto" ambiguity refusal.
        params = dict(params, **{key: str(params[key]) for key in selectors
                                 if type(params.get(key)) is int})
    if (name in ('act', 'adjust') and params.get('result_timeout') is None
        and params.get('timeout') is None):
        # Same hard maximum as wait(); the deadline the frontend stamps (MCP
        # call budget) still bounds it. The CLI sends timeout=None when the
        # flag is omitted; an explicit 0 is kept.
        # adjust settles like act (story, idle return). drag keeps 60 s: it
        # polls only for its own receipt, with no idle return, so a lost
        # receipt must not hold the call for the whole budget.
        params = dict(params, result_timeout=CALL_BUDGET_SECONDS - 10.0)
    def public_handler(context, arguments):
        # Frontend recovery can change while this call waits for its worker.
        # Check inside the existing lane, before consuming or mutating state.
        if admission_check is not None:
            refused = admission_check()
            if refused is not None:
                return refused
        # The tools that return story release images. A raw save/load command
        # runs the named tool's handler, so it releases what that tool does.
        routed = arguments['name'] if name == 'command' and (arguments or {}).get('name') in {'save', 'load'} else name
        visual = getattr(context, 'visual_delivery', None) if routed in {
            'act', 'wait', 'state', 'input_text', 'advance', 'back', 'back_all',
            'load', 'rewind', 'replay', 'drag', 'adjust'} else None
        visual_scope = visual.scope(context.client) if visual is not None else None
        visual_boundary = visual.begin(context.client, arguments) if visual is not None else None
        # Nested state/wait renders are candidates, not delivery. Publish only
        # the final response while still holding the presentation lane.
        epoch = context._presentation_lane_epoch
        # Refusal evidence is captured per call, inside the lane:
        # the table this call chose from, then the surface its act checked.
        capture = None
        if name in _REFUSAL_LOG_TOOLS:
            capture = dict(shown=table_record(context.client))
        # A composite command's action shows no screen when it applies: its
        # reads record nothing, unless the reply turns out to show it.
        held = HeldRead() if screen_deferred else None
        window = None
        if name in ("wait", "act", "input_text", "adjust", "advance"):
            start = time.monotonic()
            cap = story_handback_seconds(CALL_BUDGET_SECONDS, _story_window(context))
            window = _StoryWindow(start, min(cap, STORY_READ_SECONDS), WAIT_IDLE_SECONDS)
            # Hard transport bound independent of any shorter configured hand-back.
            end = start + min(CALL_BUDGET_SECONDS - 10.0, STORY_CAP_SECONDS)
            for key in ("_result_deadline", "_transport_deadline", "_response_deadline"):
                if isinstance(arguments.get(key), (int, float)):
                    end = min(end, arguments[key])
            explicit = arguments.get("timeout")
            if name == "input_text" and type(explicit) in (float, int) and 0 < explicit < STORY_CAP_SECONDS:
                end = min(end, start + explicit)
            arguments = dict(arguments, _result_deadline=end)
        capture_token = _ACT_REFUSAL_CAPTURE.set(capture)
        token = _COMPOSING_PUBLIC_RESPONSE.set(_COMPOSING_PUBLIC_RESPONSE.get() + 1)
        clock_token = _STORY_READ.set(window)
        try:
            with private_read(context.client, hold=held) if held is not None else contextlib.nullcontext():
                result = handler(context, arguments)
        finally:
            _STORY_READ.reset(clock_token)
            _COMPOSING_PUBLIC_RESPONSE.reset(token)
            _ACT_REFUSAL_CAPTURE.reset(capture_token)
        if capture is not None:
            _record_refusal_evidence(context, name, arguments, capture, result)
        # One publication for every reply: a sections read publishes the
        # numbers it showed, game information and a composite command's
        # applied action publish nothing, every other reply folds and
        # publishes its screen (presented_table.publish).
        kind = reply_kind(name, result, screen_deferred=screen_deferred)
        if held is not None and kind != "deferred":
            held.apply(context.client)
        result = publish(context, result, kind=kind, tool=name, fold_as=routed,
                         arguments=arguments, epoch=epoch)
        if kind not in ("screen", "deferred"):
            return result
        # A deferred reply is still this action's reply: its receipt line and
        # the images of the story it delivered are shown here, once.
        _plain_settling_continuation(context, arguments, result)
        _choose_wait_guidance(result)
        # Back carries the restored frame in its receipt. Use only the
        # controls published with this reply, without another screen read.
        if result.get("buttons") and (
                (name == "act" and result.get("transaction_state") == "settled")
                or (name == "back" and result.get("presentation_ready") and _result_succeeded(result))):
            data = result.get("_data") or {}
            if (data.get("_title_controls")
                    and not any(result.get(key) for key in ("pending", "error", "brief", "warning", "stream_closed"))):
                _add_title_guidance(result, data, data["_title_controls"], drawn=True)
        if name in ("wait", "act", "back"):
            _number_title_hint(context, result, epoch)
        if name == "wait":
            _note_superseded_action(context, arguments, result)
        # Only a text render shows the receipt line; a JSON response must not
        # hide it from the recovery wait that follows.
        if (arguments or {}).get("format", context.output_format) in ("text", "quiet"):
            _mark_rendered_receipt(context, result)
        if visual is not None:
            def attach_images(final, *, save=True):
                if isinstance(final, dict) and (
                        final.get('recovery_required') or final.get('reason') == 'bridge_unavailable'
                        or _pending_outcome_lost_to_outage(context, final)):
                    # Outage/recovery wording is finalized below, after the lane exits.
                    # Leave optional images unread rather than cache an earlier verdict.
                    return final
                return visual.attach(context, final, visual_scope, arguments, boundary=visual_boundary,
                                     tool_name=name, save=save)
            from .presentation_lane import after_public_flush
            # Rows released at the lane's flush anchor images too, and the
            # visual cursor is checkpointed with the reader after it.
            if not after_public_flush(lambda final: attach_images(final, save=False)):
                result = attach_images(result)
        return result
    result = run_public_tool(ctx, name, params, public_handler)
    if isinstance(result, dict) and result.get("recovery_required"):
        from .presentation_lane import recovery_guidance
        # Bridge diagnostics describe the operation; frontend guidance reflects
        # the tools this session can actually call.
        result["message"] = recovery_guidance(ctx)
    if isinstance(result, dict) and result.get("reason") == "bridge_unavailable":
        from .action_outcome import action_outcome
        from .presentation_lane import bridge_outage_message
        # One outage result for every tool, worded for this session's tools.
        # A resumed nonce did nothing now, but its earlier outcome is unknown.
        result["error"] = bridge_outage_message(ctx, refused=action_outcome(result) == "refused")
    elif isinstance(result, dict) and _pending_outcome_lost_to_outage(ctx, result):
        from .presentation_lane import bridge_outage_message
        # A pending or unconfirmed action keeps its outcome, but "still
        # settling, call wait again" is not true of a bridge that is down.
        nonce = result.get("action_nonce") or (result.get("transaction") or {}).get("action_nonce")
        result["warning"] = bridge_outage_message(ctx, refused=False) + (
            " Then continue with {}.".format(_wait_ref(nonce)) if nonce else "")
    if name in ("wait", "act", "state", "advance", "input_text", "recover_transport"):
        _finish_stream_reply(ctx, result)
    return result


# Receipt-read failures of an earlier action, not of this call's own work.
_OUTAGE_OBSERVATION_REASONS = frozenset({
    "transaction_read_timeout", "bridge_unreachable", "action_observation_failed"})


def _pending_outcome_lost_to_outage(ctx, result) -> bool:
    from .action_outcome import action_outcome
    transaction = result.get("transaction") if isinstance(result.get("transaction"), dict) else {}
    reason = result.get("reason") or transaction.get("reason")
    unreachable = getattr(ctx.client, "bridge_unreachable", None)
    return (reason in _OUTAGE_OBSERVATION_REASONS and action_outcome(result) in {"unconfirmed", "pending"}
            and callable(unreachable) and unreachable())
