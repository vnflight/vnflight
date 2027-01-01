"""Shared cached AST parser and isolated function loader for vnflight.rpy specifications.

Tracked as a standalone non-test helper module so canonical specification suites
and active shim tests share one compilation cache without cross-test imports.
"""
from __future__ import annotations

import ast
import copy
from functools import lru_cache
import gc
import json
from pathlib import Path
import pickle
import re
import textwrap
import types

ROOT = Path(__file__).resolve().parents[1]
SHIM = ROOT / "vnflight.rpy"


_PYTHON_BLOCK_RE = re.compile(
    r"^\s*(?:(?:init(?:\s+[-\d]+)?\s+python)|(?:python(?:\s+\w+)?)):\s*$"
)

def _indent_width(line: str) -> int:
    return len(line) - len(line.lstrip(" "))

def iter_python_blocks(source: str) -> list[tuple[int, str]]:
    """Return ``(start_line, code)`` for Ren'Py Python blocks."""
    lines = source.splitlines()
    blocks: list[tuple[int, str]] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if not _PYTHON_BLOCK_RE.match(line):
            i += 1
            continue

        header_indent = _indent_width(line)
        start_line = i + 1
        i += 1
        body: list[str] = []
        while i < len(lines):
            current = lines[i]
            if current.strip() and _indent_width(current) <= header_indent:
                break
            body.append(current)
            i += 1
        blocks.append((start_line, textwrap.dedent("\n".join(body)).strip()))
    return blocks

def parse_rpy_python(path: Path) -> ast.Module:
    return _clone_cached_module(_decoded_source(path.read_bytes()), str(path))

def _parse_rpy_source(source: str, filename: str) -> ast.Module:
    merged = "\n\n".join(
        f"# from {Path(filename).name}:{line_no}\n{block}"
        for line_no, block in iter_python_blocks(source)
        if block
    )
    return ast.parse(merged, filename=filename)

@lru_cache(maxsize=8)
def _decoded_source(raw: bytes) -> str:
    # Read bytes on every request. Neither size nor mtime identifies an edit.
    return raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")

def _shim_source():
    return _decoded_source(SHIM.read_bytes())

@lru_cache(maxsize=8)
def _whole_tree(source, filename):
    # Only for callers walking the entire tree. Keep mutations out of the
    # shared index, including edits to child nodes and location attributes.
    module, _ = _fixture_source_index(source, filename)
    return pickle.dumps(module, protocol=pickle.HIGHEST_PROTOCOL)

def _clone_cached_module(source: str, filename: str) -> ast.Module:
    template = _whole_tree(source, filename)
    # A full clone builds hundreds of thousands of acyclic objects. Avoid
    # repeatedly tracing the partially built tree during this single copy.
    enabled = gc.isenabled()
    try:
        gc.disable()
        return pickle.loads(template)
    finally:
        if enabled:
            gc.enable()

def parse_shim_python() -> ast.Module:
    return _clone_cached_module(_shim_source(), str(SHIM))

@lru_cache(maxsize=4)
def _cached_builtin_table(source: str, filename: str) -> tuple[tuple[object, object], ...]:
    module, _ = _fixture_source_index(source, filename)
    node = next(n for n in module.body if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "_VNF_BUILTIN_COMMANDS" for t in n.targets))
    return tuple(dict(ast.literal_eval(node.value.args[0])).items())

def _builtin_table():
    return dict(_cached_builtin_table(_shim_source(), str(SHIM)))

def function_node(module: ast.Module, name: str) -> ast.FunctionDef:
    # Level-1 breadth-first scan matches ast.walk's first hit without expanding child deques.
    for node in module.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    for node in ast.walk(module):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"Function not found in shim Python blocks: {name}")

@lru_cache(maxsize=4)
def _fixture_source_index(source: str, filename: str):
    """Private, read-only templates; public AST helpers still return fresh trees."""
    module = _parse_rpy_source(source, filename)
    functions = {}
    for node in ast.walk(module):
        if isinstance(node, ast.FunctionDef):
            functions.setdefault(node.name, node)  # Match function_node's first hit.
    return module, functions

@lru_cache(maxsize=4)
def _function_referenced_names(source: str, filename: str) -> dict[str, frozenset[str]]:
    """Precompute referenced ast.Name identifiers once per shim source revision."""
    _, functions = _fixture_source_index(source, filename)
    return {
        fn_name: frozenset(child.id for child in ast.walk(fn_node) if isinstance(child, ast.Name))
        for fn_name, fn_node in functions.items()
    }

def _indexed_function(functions, name):
    try:
        return functions[name]
    except KeyError:
        raise AssertionError(f"Function not found: {name}") from None

_EXECUTOR_DELIVERY_HELPERS = ("_vnf_deliver_advance", "_vnf_dismiss_key_event", "_vnf_slow_text_ids",
                               "_vnf_button_event_overridden", "_vnf_click_root_target",
                               "_vnf_click_through_root", "_vnf_root_event", "_vnf_dismiss_press", "_vnf_pacing_kept",
                               "_vnf_choice_action_parts")

def shim_nodes(*names, classes=()):
    """Fresh selected ASTs without parsing the entire shim for each example.

    Keep the templates private and key them by source bytes, not timestamps.
    Compilers, mutation probes and callers may freely modify the returned nodes.
    Function selection matches function_node; class selection is top-level only.
    """
    return pickle.loads(_selected_templates(_shim_source(), str(SHIM), names, tuple(classes)))

@lru_cache(maxsize=256)
def _selected_templates(source, filename, names, classes):
    module, functions = _fixture_source_index(source, filename)
    if "_vnf_execute_native_action_once" in names:
        # The executor's native delivery helpers (advance and clicks).
        names = names + tuple(name for name in _EXECUTOR_DELIVERY_HELPERS if name not in names)
    if "_vnf_choice_action_facts" in names and "_vnf_control_flow_end" not in names:
        names = names + ("_vnf_control_flow_end",)  # The one control-flow rule it reads.
    nodes = [_indexed_function(functions, name) for name in names]
    for name in classes:
        matches = [node for node in module.body if isinstance(node, ast.ClassDef) and node.name == name]
        if len(matches) != 1:
            raise AssertionError(f"Expected one top-level class: {name}")
        nodes.append(matches[0])
    return pickle.dumps(nodes, protocol=pickle.HIGHEST_PROTOCOL)

@lru_cache(maxsize=4)
def _support_prelude_code(source: str, filename: str):
    """Compile the 15k-line shared shim support prelude once per source revision.

    Cache code objects only, never executed globals; content keys detect same-size edits.
    """
    module, functions = _fixture_source_index(source, filename)
    support_assignments = {"_vnf_flow_rules", "_VNF_BUILTIN_COMMANDS", "_VNF_BUILTIN_COMMAND_NAMES", "_VNF_NATIVE_DICT_TYPE", "_VNF_NATIVE_LIST_TYPE", "_VNF_NATIVE_OBJECT_TYPE",
                           "_VNF_SCREEN_CATEGORIES", "_VNF_NAV_ACTIONS", "_VNF_QUICK_FILE_ACTIONS", "_VNF_FILE_SLOT_SCREENS",
                           "_VNF_INTERRUPTED_EXITS", "_VNF_CLI_COMMAND_NAMES", "_VNF_CLI_VERBS"}
    selected = [
        node for node in module.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id in support_assignments
            for target in node.targets
        )
    ]
    support_functions = (
        "_vnf_validate_json_strings",
        "_vnf_native_control_transfer",
        "_vnf_native_exit", "_vnf_native_exit_ran", "_vnf_native_exit_reason",
        "_vnf_menu_adopt_request",
        "_vnf_bind_menu_setup", "_vnf_suspended_menu_state",
        "_vnf_validate_wire_json", "_vnf_repair_wire_surrogates",
        "_vnf_encode_wire",
        "_vnf_playback_status", "_vnf_video_playing", "_vnf_native_afm_plays",
        "_vnf_rebase_nvl_scroll", "_vnf_choice_scroll_live",
        "_vnf_release_choice_scroll", "_vnf_choice_scroll_active",
        "_vnf_choice_scroll_failed", "_vnf_choice_scroll_guard", "_vnf_choice_scroll_scope_current",
        "_vnf_change_choice_scroll",
        "_vnf_choice_content_box",
        "_vnf_choice_viewports",
        "_vnf_choice_viewport_route",
        "_vnf_choice_viewport_route_matches",
        "_vnf_prescroll_to_choice",
        "_vnf_observation_ready", "_vnf_wire_row", "_vnf_title_showing", "_vnf_interaction_owner", "_vnf_back_target_screen", "_vnf_displayable_children", "_vnf_menu_republication",
        "_vnf_capture_input_types", "_vnf_input_type", "_vnf_input_scalar",
        "_vnf_discover_input_widget", "_vnf_publish_input_controls",
        # Layout names and adapter locators of walked controls.
        "_vnf_apply_layout_names", "_vnf_layout_names", "_vnf_layout_text_kind", "_vnf_layout_order",
        "_vnf_binding_instance_dict", "_vnf_apply_input_control_transforms", "_vnf_control_locator",
        "_vnf_screen_widget_ids", "_vnf_style_name",
        "_vnf_key_consumer", "_vnf_key_event", "_vnf_key_route_type", "_vnf_key_route_event_current",
        "_vnf_key_matcher", "_vnf_key_scan_matcher", "_vnf_key_scan_match",
        "_vnf_key_route_facts", "_vnf_key_route_facts_checked", "_vnf_key_route_result",
        "_vnf_key_config_snapshot", "_vnf_key_scan_prepare", "_vnf_key_scan_current",
        "_vnf_key_sequence", "_vnf_key_function", "_vnf_key_same_function",
        "_vnf_key_periodic_passive", "_vnf_capture_key_periodic_types", "_vnf_key_action_supported", "_vnf_live_key_action",
        "_vnf_key_consumer_checked", "_vnf_key_maps_native", "_vnf_key_match", "_vnf_key_expansion_bounded", "_vnf_key_class_attr", "_vnf_key_frame_pending",
        "_vnf_call_native_input",
        "_vnf_input_callback", "_vnf_input_widget_current", "_vnf_report_input_delivery", "_vnf_input_blocked_by_modal", "_vnf_input_covering_modal",
        "_vnf_input_mask_current", "_vnf_reoffer_native_input",
        "_vnf_capture_input_privacy",
        "_vnf_native_input_current", "_vnf_retire_before_native_input", "_vnf_native_prompt_text", "_vnf_input_after_draw",
        "_vnf_input_callbacks_current", "_vnf_input_callback_key",
        "_vnf_drag_retire", "_vnf_drag_render_ready", "_vnf_drag_interact",
        "_vnf_drag_after_draw",
        "_vnf_drag_after_draw_checked", "_vnf_drag_decode_checked", "_vnf_fail_drag_hook",
        "_vnf_button_is_selected", "_vnf_selection_drawn", "_vnf_style_selection_differs", "_vnf_selection_values_differ", "_vnf_prefix_image_name", "_vnf_prefix_resolution", "_vnf_drawn_selected_prefix", "_vnf_atl_handler_maps", "_vnf_engine_role_state", "_vnf_selection_atl_maps", "_vnf_atl_draws_selection", "_vnf_action_metadata_detail", "_vnf_already_selected_menu",
        "_vnf_visual_input_masked", "_vnf_masked_form", "_vnf_action_descriptions", "_vnf_describe_screen_buttons",
        "_vnf_observation_max_duration", "_vnf_button_observation_delay",
        "_vnf_button_idle_image", "_vnf_copy_transform_data", "_vnf_valid_transform_rows",
        "_vnf_button_action_shape", "_vnf_button_locator",
        "_vnf_screen_locator_index", "_vnf_locator_peer_key", "_vnf_button_facts", "_vnf_pointer_target_reachable",
        "_vnf_author_text_string", "_vnf_holds_text_input", "_vnf_author_text", "_vnf_author_group",
        "_vnf_pointer_target_verdict", "_vnf_pointer_snapshot", "_vnf_is_action_widget", "_vnf_is_viewport",
        "_vnf_is_displayable", "_vnf_screen_depth_exceeded",
        "_vnf_native_dismiss_passive", "_vnf_native_dismiss_route", "_vnf_native_dismiss_target", "_vnf_native_dismiss_current", "_vnf_native_dismiss_rows", "_vnf_run_native_dismiss",
        "_vnf_capture_hyperlink_defaults", "_vnf_hyperlink_assessment",
        "_vnf_hyperlink_labels", "_vnf_hyperlink_kind", "_vnf_hyperlink_facts", "_vnf_hyperlink_current",
        "_vnf_hyperlink_hit", "_vnf_hyperlink_layout_pending", "_vnf_prepare_hyperlink_layouts",
        "_vnf_run_hyperlink", "_vnf_hyperlink_binding", "_vnf_hyperlink_rows",
        "_vnf_button_alternate", "_vnf_alternate_rows", "_vnf_live_alternate_action",
        "_vnf_dialogue_links_waiting", "_vnf_report_external_links", "_vnf_wrap_hyperlink_afm",
        "_vnf_timer_clock", "_vnf_timed_scope", "_vnf_timed_held", "_vnf_internal_timer",
        "_vnf_exempt_timer", "_vnf_timer_can_end_decision", "_vnf_timer_outcome", "_vnf_timer_part_outcome",
        "_vnf_timer_event_blocked", "_vnf_timer_observe", "_vnf_timer_writer_parts", "_vnf_timer_tick_progress",
        "_vnf_countdown_sibling", "_vnf_check_timer_identity", "_vnf_timed_tree", "_vnf_timed_idle", "_vnf_timed_metadata", "_vnf_timer_finished",
        "_vnf_if_alternatives", "_vnf_timer_branches", "_vnf_timer_branches_can_end", "_vnf_timer_may_end", "_vnf_timer_holds_decision", "_vnf_function_may_end", "_vnf_code_reads",
        "_vnf_code_class", "_vnf_code_class_attr",
        "_vnf_timer_terminal_outcome", "_vnf_timer_target_changed", "_vnf_timer_branches_outcome", "_vnf_timer_alternatives", "_vnf_timer_cosmetic",
        "_vnf_wrap_timer_event", "_vnf_wrap_timer_render", "_vnf_timed_current",
        "_vnf_release_timer", "_vnf_timed_rows", "_vnf_timed_controls", "_vnf_cmd_timed_observed",
        "_vnf_current_pause", "_vnf_pause_is_timed", "_vnf_observe_pausebehavior", "_vnf_presented_say",
        "_vnf_menu_pointer_verdict", "_vnf_menu_pointer_targets",
        "_vnf_story_extension_delta", "_vnf_same_source_rows", "_vnf_returns_same_object", "_vnf_names_another_object", "_vnf_binding_objects", "_vnf_shown_object_changed",
        "_vnf_control_owner", "_vnf_current_row_bindings", "_vnf_unread_binding_value", "_vnf_current_key_bindings", "_vnf_same_facts", "_vnf_story_decoration", "_vnf_say_recorded", "_vnf_is_plain_value",
        "_vnf_prepare_menu_choice", "_vnf_plan_choice", "_vnf_menu_entry_action", "_vnf_label_words", "_vnf_text_names_label", "_vnf_label_named_by", "_vnf_choice_action_parts", "_vnf_decide_auto_resolve",
        "_vnf_competing_input", "_vnf_autoskip_other_controls", "_vnf_button_is_decision_control", "_vnf_categorize_action",
        "_vnf_run_menu_choice", "_vnf_reveal_menu_choice", "_vnf_mark_focus_snapshot_stale",
        "_vnf_button_event_overridden", "_vnf_click_root_target", "_vnf_click_through_root", "_vnf_root_event",
        "_vnf_choice_setup_apply", "_vnf_finish_choice_attempt", "_vnf_match_menu_rows", "_vnf_menu_label_forms",
        "_vnf_menu_opens_another", "_vnf_menu_label_explains",
        "_vnf_promote_choice", "_vnf_control_flow_end", "_vnf_choice_action_facts", "_vnf_choice_action_kinds", "_vnf_record_menu_completion", "_vnf_record_menu_click",
        "_vnf_wrap_menu_call_screen", "_vnf_screen_binding", "_vnf_called_screen_owner",
        "_vnf_screen_input_eligible", "_vnf_input_observation_current",
        "_vnf_resolve_promoted_choice", "_vnf_resolve_widget_choice", "_vnf_resolve_captured_choice", "_vnf_resolve_legacy_choice",
        "_vnf_action_is_sensitive", "_vnf_button_is_sensitive",
        "_vnf_slider_number", "_vnf_wire_number",
        "_vnf_validate_save_namespace", "_vnf_save_name_collision",
        "_vnf_save_path_fits",
        "_vnf_verified_save", "_vnf_replace_save_file", "_vnf_save_version", "_vnf_pin_save_version", "_vnf_held_save_metadata", "_vnf_claim_save_file", "_vnf_shared_cycle", "_vnf_create_save_file", "_vnf_save_destination", "_vnf_save_digest",
        "_vnf_slot_metadata", "_vnf_same_save_name", "_vnf_save_owner_kind", "_vnf_save_metadata_owner", "_vnf_save_copies", "_vnf_location_copy",
        "_vnf_quick_save_plan", "_vnf_copies_owner",
        "_vnf_hidden_other_copies", "_vnf_hidden_refused_copy", "_vnf_named_save_slots", "_vnf_other_save_error", "_vnf_game_save_locations",
        "_vnf_action_binding_fields", "_vnf_binding_type_name", "_vnf_capture_binding_value",
        "_vnf_capture_binding_header",
        "_vnf_binding_container_kind", "_vnf_binding_instance_dict", "_vnf_binding_reduce",
        "_vnf_input_field_lists", "_vnf_stored_field", "_vnf_dotted_owners", "_vnf_same_input_target",
        "_vnf_binding_uses_sdk_dict_equality", "_vnf_binding_scalar_key",
        "_vnf_compare_action_binding_records",
        "_vnf_capture_action_binding", "_vnf_capture_sdk_action_types",
        "_vnf_capture_sdk_recovery_functions",
        "_vnf_is_lasting_callable", "_vnf_is_c_method", "_vnf_names_another_callable", "_vnf_names_another_value", "_vnf_binding_value_assessment", "_vnf_assess_action_binding", "_vnf_binding_policy_refusal", "_vnf_count_binding_outcome",
        "_vnf_bind_interaction_revisions",
        "_vnf_displayable_source_location",
        "_vnf_screen_input_snapshot", "_vnf_screen_roots_above_modal", "_vnf_screen_root_blocker",
        "_vnf_observe_notification", "_vnf_observe_transient_text", "_vnf_transient_text",
        "_vnf_information_row_reachable", "_vnf_locator_reachable", "_vnf_native_screen_displayable",
        "_vnf_native_menu_screen_binding", "_vnf_native_menu_uses_callback", "_vnf_call_native_menu",
        "_vnf_live_button_action", "_vnf_hidden_menu_indices",
        "_vnf_collect_reachable_buttons",
        "_vnf_update_menu_visibility",
        "_vnf_menu_rendered_buttons",
        "_vnf_signature_value",
        "_vnf_state_lifetimes", "_vnf_reset_timeline_state", "_vnf_rollback_landing", "_vnf_resume_parent_menu",
        "_vnf_note_shim_advance", "_vnf_take_shim_advance",
        "_vnf_rendered_text_tokens", "_vnf_text_tokens_markup", "_vnf_apply_custom_text_tags",
        "_vnf_setting_schema", "_vnf_validate_setting", "_vnf_poll_interval",
        "_vnf_guard_hook", "_vnf_observer_hook", "_vnf_install_hook", "_vnf_wrap_engine_call", "_vnf_pause_dismiss_reason", "_vnf_pause_arguments", "_vnf_restore_preamble",
        "_vnf_menu_active", "_vnf_pause_autoskip", "_vnf_operator_debug_enabled", "_vnf_publish_narration",
        "_vnf_engine_entry", "_vnf_checked_observation_preparation", "_vnf_retire_faulted_input", "_vnf_prepare_observation", "_vnf_prepare_pre_resolve_steps", "_vnf_rewind_without_force", "_vnf_clock", "_vnf_nvl_auto_scroll_tick_checked",
        "_vnf_bind_elapsed_wait", "_vnf_condition", "_vnf_event", "_vnf_thread",
        "_vnf_call_adapter_observer", "_vnf_note_adapter_failure",
        "_vnf_adapter_registration", "_vnf_validate_adapter_callback", "_vnf_validate_adapter_name",
        "_vnf_register_engine_callback", "_vnf_reassert_engine_callbacks",
        "_vnf_register_label_callback", "_vnf_reassert_label_callbacks",
        "_vnf_call_visual", "_vnf_observe_visual", "_vnf_observe_layer_text",
        "_vnf_transform_hides_text", "_vnf_publish_layer_caption",
        "_vnf_layer_caption_text", "_vnf_layer_caption_state", "_vnf_layer_caption_snapshot",
        "_vnf_story_choice_coverage",
        "_vnf_extend_scope", "_vnf_extend_delta", "_vnf_fast_continuation_parent",
        "_vnf_story_edit_metadata", "_vnf_publish_story_event",
        "_vnf_menu_redisplay_statement",
        "_vnf_is_mapping", "_vnf_is_list", "_vnf_is_sequence", "_vnf_input_characters",
        "_vnf_capture_inventory_stats",
        "_vnf_progress_node_event", "_vnf_publish_resume_progress", "_vnf_baseline_progress_checks",
        "_vnf_publish_adapter_ending", "_vnf_defer_progress_baseline", "_vnf_classify_title_return",
        "_vnf_stringify", "_vnf_text", "_vnf_native_str", "_vnf_escape_save_name", "_vnf_unescape_save_name",
        "_vnf_receipt", "_vnf_publish_request", "_vnf_menu_request_scope",
        "_vnf_fail_pre_resolve", "_vnf_report_pending_choice",
        "_vnf_queue_native_click", "_vnf_queue_command_click", "_vnf_navigation_nonce",
        "_vnf_native_pending", "_vnf_cancel_button_observation", "_vnf_restrict_launch_file",
        "_vnf_show_button_outline", "_vnf_button_outline_geometry",
        "_vnf_run_button_action", "_vnf_agent_callback", "_vnf_input_link_evidence",
        "_vnf_external_action_urls", "_vnf_open_url_wrapper", "_vnf_run_agent_action", "_vnf_note_prompt_action",
        "_vnf_wrap_open_url_action",
        "_vnf_browser_is_opener", "_vnf_guard_external_url", "_vnf_observed_external_result",
        "_vnf_wrap_browser_opener", "_vnf_install_external_url_guards",
        "_vnf_target_focus_entry", "_vnf_prepare_focus_actions", "_vnf_run_focus_actions",
        "_vnf_target_activation_current", "_vnf_click_scope", "_vnf_click_scope_current",
        "_vnf_click_masked", "_vnf_release_target_hover", "_vnf_click_render_ready", "_vnf_abandon_click_render", "_vnf_fact_moves_story", "_vnf_action_moves_story", "_vnf_action_is_playback_control", "_vnf_story_reads_on", "_vnf_button_is_playback_control", "_vnf_story_motion_state", "_vnf_click_started_story_motion", "_vnf_click_story_moved_on",
        "_vnf_retire_target_hover_claim", "_vnf_leave_target_hover_claim",
        "_vnf_begin_native_menu_entry", "_vnf_finish_native_menu_entry", "_vnf_complete_click",
        "_vnf_cancel_unexecuted_native_actions", "_vnf_finish_native_command",
        "_vnf_command_key_alias", "_vnf_screen_command_refusal", "_vnf_key_dispatch_known",
        "_vnf_rewind_refusal_reason", "_vnf_story_shown_before", "_vnf_story_entry_key",
        "_vnf_claim_rewind_hold", "_vnf_release_rewind_hold",
        "_vnf_claim_interact_rewind_hold",
        "_vnf_abandon_rewind_hold", "_vnf_claim_mouse_events", "_vnf_release_mouse_claim",
        "_vnf_buffer_polled_command", "_vnf_reject_stale_polled_command",
        "_vnf_startup_node", "_vnf_startup_node_names",
        "_vnf_prepare_action_surface", "_vnf_surface_screen_buttons",
        "_vnf_in_engine_startup", "_vnf_in_replay", "_vnf_in_game_menu_context", "_vnf_stamp_startup_event",
        "_vnf_menu_is_current", "_vnf_context_token", "_vnf_suspend_foreign_menu",
        "_vnf_flow_command_refusal", "_vnf_plain_text", "_vnf_player_visible_text", "_vnf_label_list",
        "_vnf_capture_begin", "_vnf_capture_record", "_vnf_capture_invalidate", "_vnf_capture_finish",
        "_vnf_restore_capture_ready", "_vnf_publish_restore_capture",
        "_vnf_begin_load_attempt", "_vnf_finish_load_attempt", "_vnf_fail_load_attempt",
        "_vnf_wrap_load_unfreeze", "_vnf_wrap_load_failed", "_vnf_restore_for_loaded_log",
        "_vnf_back_capture_ready", "_vnf_publish_back_capture",
        "_vnf_pref_claim", "_vnf_pref_release", "_vnf_pref_restore_all",
        "_vnf_command_refusal",
        "_vnf_pref_player_changed", "_vnf_pref_apply", "_vnf_pref_restore_value", "_vnf_finish_quit",
        "_vnf_pref_stamps", "_vnf_pref_tick", "_vnf_pref_settle",
        "_vnf_pref_sync_auto_advance", "_vnf_stash_pref", "_vnf_unstash_pref",
        "_vnf_pref_sync_fast_forward",
        "_vnf_reconcile_stashed_prefs",
        "_vnf_poll_binding",
        "_vnf_poll_worker_current",
        "_vnf_close_poll_socket", "_vnf_cancel_request_poll_io",
        "_vnf_raw_poll_get", "_vnf_is_loopback_host",
        "_vnf_new_poll_worker",
        "_vnf_start_poll_worker",
        "_vnf_wait_poll_worker",
        "_vnf_request_poll_current",
        "_vnf_retire_request_poll",
        "_vnf_arm_request_poll",
        "_vnf_stop_request_acquisition",
        "_vnf_reconcile_request_input_policy",
        "_vnf_publish_polled_action",
        "_vnf_live_request_poll_scope",
        "_vnf_capture_request_poll_boundary",
        "_vnf_rearm_request_poll_boundary",
        "_vnf_collect_request_poll",
        "_vnf_wake_legacy_input",
    )
    # The applied-text guard was added after the frozen parent used by its
    # regression controls; that parent has no call site needing this helper.
    if "_vnf_input_text_applied" in functions:
        support_functions += ("_vnf_input_text_applied",)
    support_functions += tuple(name for name in (
        "_vnf_control_label_text", "_vnf_control_label_visible_text", "_vnf_control_label_width_fold", "_vnf_control_label_key",
        "_vnf_control_label_aliases", "_vnf_match_control_label",
        "_vnf_control_label_is_prompt", "_vnf_control_label_is_hidden_chrome", "_vnf_control_label_ranked_match",
        "_vnf_control_label_letter", "_vnf_control_label_spaceless", "_vnf_control_label_hangul", "_vnf_control_label_word_char", "_vnf_control_label_splits_number", "_vnf_control_label_match_kind",
        # The act refusal for a prompt or disabled row.
        "_vnf_act_row_refusal",
        "_vnf_hyperlink_render_points", "_vnf_hyperlink_probe_points",
        "_vnf_menu_listing_map", "_vnf_note_menu_interaction", "_vnf_autoskip_transform_claims", "_vnf_menu_offers_a_choice", "_vnf_menu_row_is_option",
        # This frame's menu action rows: every row site calls them.
        "_vnf_walk_action_screens", "_vnf_menu_screen_buttons", "_vnf_menu_action_rows",
        # The walk's early screen build.
        "_vnf_build_screen_early",
        # Guidance naming host tools in both interfaces.
        "_vnf_guidance",
        # One refusal constructor and one receipt path.
        "_vnf_refusal", "_vnf_owe_command_result", "_vnf_publish_command_result",
        # The dispatcher's before/after-execution rule and its handlers.
        "_vnf_command_phase",
        # One act admission for both act paths; the button click it leads to.
        "_vnf_act_admission", "_vnf_cmd_act_button",
        # Save naming and the save store's file locations.
        "_vnf_bare_number_slot", "_vnf_page_one_slot", "_vnf_bare_quick_load_target", "_vnf_active_save_locations", "_vnf_file_save_locations",
        # Shared predicates: menu return identity, a stuck skip, the key event prelude.
        "_vnf_same_return_value", "_vnf_is_plain_value", "_vnf_skip_stuck_on", "_vnf_key_event_prelude",
        "_vnf_native_afm_plays", "_vnf_native_afm_paused",
        # Which say queued an NVL row.
        "_vnf_await_nvl_row_say", "_vnf_claim_nvl_row_say", "_vnf_nvl_row_say_serial",
        # The published interaction surface (rows and the tables keyed by them).
        "_vnf_set_interaction_surface", "_vnf_retain_interaction_surface",
        "_vnf_interaction_surface_snapshot", "_vnf_restore_interaction_surface",
    ) if name in functions)
    selected.extend(_indexed_function(functions, name) for name in support_functions)
    selected.extend(node for node in module.body
                    if isinstance(node, ast.ClassDef) and node.name in ('_VNFPublicCallable', '_VNFAutoSkipState', '_VNFRequestScope', '_VNFDeferredCommand', '_VNFExternalLinkReturned', '_VNFGuidance', '_VNFControlOwner'))
    # fix_missing_locations mutates ASTs, including the support templates.
    tree = ast.Module(body=copy.deepcopy(selected), type_ignores=[])
    ast.fix_missing_locations(tree)
    return compile(tree, filename, "exec"), frozenset(support_functions)

@lru_cache(maxsize=1024)
def _single_function_code(source: str, filename: str, name: str):
    """Compile one template FunctionDef once per process; execute into fresh globals per call."""
    _, functions = _fixture_source_index(source, filename)
    tree = ast.Module(body=[copy.deepcopy(_indexed_function(functions, name))], type_ignores=[])
    ast.fix_missing_locations(tree)
    return compile(tree, filename, "exec")

@lru_cache(maxsize=512)
def _custom_node_code(filename: str, pickled_node: bytes):
    """Compile a caller-constructed or mutated AST node keyed by its serialized form."""
    node = pickle.loads(pickled_node)
    tree = ast.Module(body=[node], type_ignores=[])
    ast.fix_missing_locations(tree)
    return compile(tree, filename, "exec")

_SAVE_STORE_HELPERS = ("_vnf_debug_paths", "_vnf_copy_checkpoint", "_vnf_save_digest",
                       "_vnf_save_destination", "_vnf_claim_save_file", "_vnf_create_save_file",
                       "_vnf_replace_save_file", "_vnf_file_save_locations", "_vnf_active_save_locations",
                       "_vnf_slot_metadata", "_vnf_same_save_name", "_vnf_save_metadata_owner",
                       "_vnf_isolate_save_locations", "_vnf_private_location", "_vnf_private_save_directory",
                       "_vnf_guard_private_save_backend",
                       "_vnf_private_save_backend", "_vnf_install_private_save_guard", "_vnf_shared_save_tag")

def exec_shim_nodes(nodes: list[ast.AST], namespace: dict | None = None, *, _source: str | None = None) -> dict:
    """Execute cached compilation in fresh fixture state on every call."""
    filename = str(SHIM)
    source = _shim_source() if _source is None else _source
    _, functions = _fixture_source_index(source, filename)
    mode_helper = "_vnf_effective_dialogue_advance_mode"
    # Playback status needs this dependency, but callers may deliberately stub
    # it to isolate their pacing mode. An explicitly requested AST still wins.
    if mode_helper not in (namespace or {}) and not any(
            isinstance(node, ast.FunctionDef) and node.name == mode_helper for node in nodes):
        nodes = [_indexed_function(functions, mode_helper), *nodes]
    names = set(node.name for node in nodes if isinstance(node, ast.FunctionDef))
    if names & {"_vnf_cmd_save", "_vnf_cmd_saves", "_vnf_cmd_load"}:
        # The one dependency list of the save commands' store helpers, for
        # load_shim_functions and for tests that build their own node list:
        # an isolated launch keeps its saves in its private location first.
        helpers = [name for name in _SAVE_STORE_HELPERS if name not in names and name not in (namespace or {})]
        nodes = [*nodes, *(_indexed_function(functions, name) for name in helpers)]
        names.update(helpers)
    prelude_code, support_names = _support_prelude_code(source, filename)
    extra_codes = []
    seen_template_names: set[str] = set()
    for n in nodes:
        if isinstance(n, ast.FunctionDef) and functions.get(n.name) is n:
            if n.name in support_names or n.name in seen_template_names:
                continue
            seen_template_names.add(n.name)
            extra_codes.append(_single_function_code(source, filename, n.name))
        else:
            extra_codes.append(_custom_node_code(filename, pickle.dumps(n, protocol=pickle.HIGHEST_PROTOCOL)))
    loaded = namespace if namespace is not None else {}
    if names & {"_vnf_cmd_save", "_vnf_cmd_saves", "_vnf_cmd_load"}:
        # Without a save tag the save store behaves as an isolated launch's:
        # no ownership checks. Shared-store tests set _vnf_save_tag, and the
        # store is not private unless a test says so.
        if "_vnf_save_tag" not in names:
            loaded.setdefault("_vnf_save_tag", lambda: None)
        if "_vnf_private_saves" not in names:
            loaded.setdefault("_vnf_private_saves", lambda: False)
    class RuntimeProxy:
        # Preserve the fixture API while executing the production module-owned
        # fields. Tests can still replace a field and inspect its new value.
        def __getattr__(self, name):
            try:
                return loaded[name]
            except KeyError:
                raise AttributeError(name)
        def __setattr__(self, name, value):
            loaded[name] = value
    loaded.setdefault("_vnf_back_pending", None)
    loaded.setdefault("_vnf_button_observation_target", None)
    loaded.setdefault("_vnf_button_observation_start", None)
    loaded.setdefault("_vnf_button_observation_focus_applied", False)
    loaded.setdefault("button_outline_displayable", None)
    loaded.setdefault("native_command_pending", None)
    loaded.setdefault("menu_records", {})
    loaded.setdefault("_vnf_request_snapshots", {})
    loaded.setdefault("_vnf_input_control_transforms", [])
    loaded.setdefault("_vnf_command_result_cache", {})
    loaded.setdefault("_vnf_command_result_order", [])
    loaded.setdefault("_vnf_remember_command_result", lambda nonce, event:
                      loaded["_vnf_command_result_cache"].update({nonce: dict(event)}) if nonce else None)
    loaded.setdefault("_vnf_command_capabilities", {
        name: ("remote", None) for name in loaded.get("_vnf_command_handlers", {})})
    loaded.setdefault("preference_claims", {})
    loaded.setdefault("rollforward_resume_pending", False)
    loaded.setdefault("command_poll_epoch", object())
    loaded.setdefault("display_say_payload", None)
    loaded.setdefault("last_say_text", None)
    loaded.setdefault("_vnf_runtime", RuntimeProxy())
    if not isinstance(loaded["_vnf_runtime"], RuntimeProxy):
        for key, value in (("preference_claims", {}), ("_vnf_back_pending", None), ("_vnf_request_snapshots", {}), ("native_command_pending", None),
                           ("_vnf_pending_click", None), ("_vnf_native_action_queue", None),
                           ("_vnf_button_observation_target", None),
                           ("_vnf_button_observation_start", None),
                           ("_vnf_button_observation_focus_applied", False),
                           ("button_outline_displayable", None)):
            if not hasattr(loaded["_vnf_runtime"], key):
                setattr(loaded["_vnf_runtime"], key, value)
    # Source publication now carries native context ownership. Fixtures without
    # an engine supply one stable context rather than omitting the engine fact.
    fixture_renpy = loaded.setdefault("renpy", types.SimpleNamespace())
    if not hasattr(fixture_renpy, "game"):
        fixture_renpy.game = types.SimpleNamespace()
    if not hasattr(fixture_renpy.game, "context"):
        fixture_context = object()
        fixture_renpy.game.context = lambda: fixture_context
    if not hasattr(fixture_renpy.game, "contexts"):
        fixture_renpy.game.contexts = [fixture_renpy.game.context()]
    loaded.setdefault("_vnf_log", lambda _message: None)
    loaded.setdefault("_vnf_is_renpy6", False)
    loaded.setdefault("_vnf_request", types.SimpleNamespace(
        request_id=None, is_input=False, scroll_claim=None, poll_scope=None))
    loaded.setdefault("_vnf_has_modal_overlay", lambda *a, **kw: None)
    loaded.setdefault("_vnf_has_transient_custom_screen", lambda: None)
    loaded.setdefault("_vnf_is_generic_game_menu_showing", lambda **kw: False)
    loaded.setdefault("_vnf_get_showing_screens", lambda explicit_list=None, strict=False, input_snapshot=None: [])
    loaded.setdefault("_vnf_overlay_screens", set())
    loaded.setdefault("_vnf_passive_overlay_screens", set())
    loaded.setdefault("json", json)
    loaded.setdefault("_vnf_types", types)
    loaded.setdefault("_VNF_NATIVE_SET_TYPE", set)
    # Fixture clocks/transports keep their existing injection names; production
    # now imports these modules privately so a game's store names cannot win.
    import importlib
    for module_name in ('os', 'threading', 'json', 'time', 'uuid', 'atexit', 'base64'):
        loaded.setdefault('_vnf_' + module_name + '_module',
                          loaded.get(module_name, importlib.import_module(module_name)))
    import sys
    import time
    import urllib.parse
    loaded.setdefault('_vnf_time_monotonic', time.monotonic)
    loaded.setdefault('_vnf_elapsed_time', loaded['_vnf_time_monotonic'])
    loaded.setdefault('_vnf_urllib_parse', urllib.parse)
    loaded.setdefault('_vnf_urlsplit', urllib.parse.urlsplit)
    loaded.setdefault("_vnf_sys_mod", types.SimpleNamespace(exc_info=sys.exc_info, version_info=sys.version_info, modules={}))
    loaded.setdefault("_vnf_pending_click", None)
    loaded.setdefault("_vnf_native_action_queue", None)
    loaded.setdefault("_vnf_EndInteraction", type("EndInteraction", (Exception,), {}))
    loaded.setdefault("_VNF_CONTROL_EXCEPTIONS", ())
    loaded.setdefault("_VNF_NATIVE_DISMISS_STALE", object())
    loaded.setdefault("_VNF_LOAD_SUCCESS_EXCEPTIONS", ())
    loaded.setdefault("_vnf_preresolve", types.SimpleNamespace(steps=[]))
    loaded.setdefault("basestring", str)
    loaded.setdefault("bytes", bytes)
    loaded.setdefault("_vnf_observe_rollback_resume", lambda: None)
    loaded.setdefault("_vnf_note_gameplay_event", lambda event: None)
    loaded.setdefault("_vnf_restore_event", lambda event: event)
    loaded.setdefault("_vnf_restore_request", lambda event: None)
    loaded.setdefault("_vnf_finish_back_capture", lambda: None)
    loaded.setdefault("_vnf_begin_back_capture", lambda: False)
    loaded.setdefault("_vnf_finish_restore_capture", lambda: None)
    loaded.setdefault("_vnf_begin_restore_capture", lambda: False)
    loaded.setdefault("_vnf_record_restore_screen", lambda event, texts: None)
    loaded.setdefault("_vnf_last_scrape_text_pairs", [])
    loaded.setdefault("_vnf_prompt_bodies_shown", [])
    loaded.setdefault("_vnf_last_dialogue_push", [None, None, 0.0])
    loaded.setdefault("_vnf_native_menu_entries", [])
    loaded.setdefault("_vnf_pending_click_action", loaded.get("_vnf_native_action_queue"))
    from native_displayable_types import install_fixture_types
    if "renpy" in loaded:
        install_fixture_types(loaded["renpy"])
    exec(prelude_code, loaded)
    for extra_code in extra_codes:
        exec(extra_code, loaded)
    # Binding fixtures declare their display tree; reachability executes against
    # a focus model rather than the old always-True execution stub.
    loaded.setdefault('_vnf_focus_snapshot_is_current', lambda: True)
    from native_focus_model import install_fixture_renderer
    install_fixture_renderer(loaded)
    loaded.setdefault('_vnf_autoskip', loaded['_VNFAutoSkipState']())
    loaded.setdefault('_vnf_config_defaults', {})
    for name, (_, default) in loaded['_vnf_state_lifetimes']()['boxes'].items():
        loaded.setdefault(name, [default])
    for name in loaded['_vnf_state_lifetimes']()['collections']:
        # The shim's progress edge collections are sets, the section depths a
        # dict (every action-row walk reads them); the rest are lists.
        loaded.setdefault(name, set() if name in (
            '_vnf_progress_emitted', '_vnf_progress_unknown', '_vnf_ending_edges_open',
            '_vnf_progress_label_reach') else {} if name in (
                '_vnf_screen_section_depths', '_vnf_visual_screens') else [])
    import threading
    loaded['_vnf_runtime'].command_result_lock = threading.RLock()
    for name, default in (('menu_serial', 0), ('active_menu_serial', None), ('timeline_serial', 0),
                          ('ast_menu_scope', None), ('last_say_text', None),
                          ('pause_scopes', []),
                          ('suspended_menus', []), ('_vnf_pipeline_shared', {}),
                          ('_vnf_menu_wrapper_active', False),
                          ('poll_shutdown', threading.Event()), ('poll_lock', threading.RLock()),
                          ('poll_workers', {}), ('request_poll_owner', None),
                          ('poll_enabled_token', object())):
        if not hasattr(loaded['_vnf_runtime'], name):
            setattr(loaded['_vnf_runtime'], name, default)
    # Unrelated extraction fixtures have no active drag. Execute the production
    # empty-operation lifecycle/readback paths rather than suppressing them.
    for name, default in (('drag_operation', None), ('drag_render_pending', None),
                          ('drag_deferred_cleanup', []), ('drag_frame_serial', 0),
                          ('drag_interaction_serial', 0)):
        if not hasattr(loaded['_vnf_runtime'], name):
            setattr(loaded['_vnf_runtime'], name, default)
    if not hasattr(loaded['_vnf_runtime'], 'action_binding_types'):
        loaded['_vnf_runtime'].action_binding_types = (
            loaded['_vnf_capture_sdk_action_types']() if 'renpy' in loaded else {})
    if not hasattr(loaded['_vnf_runtime'], 'action_binding_recovery_functions'):
        loaded['_vnf_runtime'].action_binding_recovery_functions = (
            loaded['_vnf_capture_sdk_recovery_functions']() if 'renpy' in loaded else {})
    if not hasattr(loaded['_vnf_runtime'], 'action_binding_serial'):
        loaded['_vnf_runtime'].action_binding_serial = 0
    if not hasattr(loaded['_vnf_runtime'], 'action_binding_rows'):
        loaded['_vnf_runtime'].action_binding_rows = None
    if not hasattr(loaded['_vnf_runtime'], 'action_binding_counts'):
        loaded['_vnf_runtime'].action_binding_counts = dict(matched_executions=0,
            unverified_executions=0, binding_changed_refusals=0, binding_unproven_refusals=0)
    pending = getattr(loaded['_vnf_runtime'], '_vnf_pending_click', None)
    if isinstance(pending, dict):
        # These executor fixtures stand in for the queue writer. Capture its
        # current owner at setup, never refresh it when the executor runs.
        pending.setdefault('interaction_owner', loaded['_vnf_context_token']())
    return loaded

def install_fixture_menu_owner(ns):
    game = ns["renpy"].game
    menu = ns["_vnf_current_menu_context"][0]
    if not isinstance(menu, dict):
        menu = {}
        ns["_vnf_current_menu_context"][0] = menu
    menu["native_input"] = (ns["_vnf_runtime"].active_menu_serial,
        ns["_vnf_runtime"].timeline_serial, game.context(), len(game.contexts))

SHOWN_INPUT_HELPERS = ('_vnf_type_input_text', '_vnf_input_type', '_vnf_retire_synthetic_input', '_vnf_input_binding_owned',
                       '_vnf_input_callbacks_current', '_vnf_input_callback_key', '_vnf_same_input_target', '_vnf_key_class_attr', '_vnf_input_field_lists', '_vnf_stored_field', '_vnf_dotted_owners',
                       '_vnf_same_return_value', '_vnf_is_plain_value',
                       '_vnf_input_binding_lost', '_vnf_note_input_write',
                       '_vnf_partial_input_reason', '_vnf_agent_callback', '_vnf_input_link_evidence',
                       '_vnf_external_action_urls', '_vnf_browser_is_opener')

def shown_input_helpers(names, namespace=None, *, _source: str | None = None):
    """The shown-input helpers the named shim functions call but lack."""
    source = _shim_source() if _source is None else _source
    ref_names = _function_referenced_names(source, str(SHIM))
    wanted, pending = [], list(names)
    while pending:
        called = ref_names.get(pending.pop())
        if called is None:
            continue
        for helper in SHOWN_INPUT_HELPERS:
            if (helper in called and helper not in names and helper not in wanted
                    and helper not in (namespace or {})):
                wanted.append(helper)
                pending.append(helper)
    return wanted

def load_shim_functions(*names: str, namespace: dict | None = None) -> dict:
    """Compile selected top-level shim functions for behavior tests."""
    # The shim snapshots built-ins as _vnf_bi_<name> at init; extracted
    # functions need them too, also when another suite (paired mods tests)
    # imports this helper without the core conftest.
    import builtins
    from python_runtime_helpers import SHIM_BUILTIN_ALIASES
    for alias in SHIM_BUILTIN_ALIASES:
        if not hasattr(builtins, "_vnf_bi_" + alias):
            setattr(builtins, "_vnf_bi_" + alias, getattr(builtins, alias))
    filename = str(SHIM)
    source = _shim_source()
    _, functions = _fixture_source_index(source, filename)
    ref_names = _function_referenced_names(source, filename)
    names = list(names)
    if '_vnf_screenshot_after_draw' in names:
        names.extend(n for n in ('_vnf_visual_still_transition', '_vnf_visual_selected_after_draw', '_vnf_visual_scene_ready',
                                '_vnf_visual_followup_after_draw', '_vnf_visual_scene_signature')
                     if n not in names and n not in (namespace or {}))
    if any(n in names for n in ('_vnf_visual_selected_after_draw', '_vnf_visual_scene_signature')):
        names.extend(n for n in ('_vnf_visual_drawn_story', '_vnf_visual_motion_signature', '_vnf_is_displayable',
                                '_vnf_displayable_children', '_vnf_is_sequence', '_vnf_visual_live_screens',
                                '_vnf_native_screen_displayable')
                     if n not in names and n not in (namespace or {}))
    if (any(n in names for n in ('_vnf_visual_selected_after_draw', '_vnf_visual_observe_screens',
                                 '_vnf_capture_screenshot'))
            and '_vnf_visual_input_masked' not in names and '_vnf_visual_input_masked' not in (namespace or {})):
        names.append('_vnf_visual_input_masked')
    if ('_vnf_visual_observe_screens' in names and '_vnf_visual_capture_possible' not in names
            and '_vnf_visual_capture_possible' not in (namespace or {})):
        names.append('_vnf_visual_capture_possible')
    if '_vnf_nvl_entry_event' in names:
        names.append('_vnf_nvl_row_display_name')
    if (any(n in names for n in ('_vnf_run_native_dismiss', '_vnf_dismiss_press'))
            and '_vnf_pacing_kept' not in names and '_vnf_pacing_kept' not in (namespace or {})):
        names.append('_vnf_pacing_kept')
    if any(name in names for name in ('_vnf_nvl_row_display_name', '_vnf_character_callback')):
        names.append('_vnf_alt_speaker_name')
    if '_vnf_character_display_name_state' in names:
        names.append('_vnf_character_raw_name_state')
    if '_vnf_note_utter_restart_return' in names and '_vnf_reload_save_pending' not in names:
        names.append('_vnf_reload_save_pending')
    if '_vnf_push_game_state' in names:
        names.append('_vnf_tag_autoskip_interaction')
        if '_vnf_text_follows_seconds' not in (namespace or {}):
            names.append('_vnf_text_follows_seconds')
    if ('_vnf_verified_save' in names and '_vnf_create_save_file' not in names
            and '_vnf_create_save_file' not in (namespace or {})):
        names.append('_vnf_create_save_file')
    # The awaited-screen helpers (prompt rows, interaction serial) follow
    # whatever loaded function references them.
    prompt_helpers = ('_vnf_prompt_body_due_tags', '_vnf_emit_prompt_story', '_vnf_modal_delta_texts',
                      '_vnf_interaction_entry', '_vnf_shown_screen_names', '_vnf_screen_name_entry',
                      '_vnf_earlier_screens', '_vnf_action_ends_interaction', '_vnf_pause_awaited_kinds',
                      '_vnf_interaction_click_dismisses', '_vnf_keysym_triggerable',
                      '_vnf_current_pause', '_vnf_pause_is_timed', '_vnf_control_flow_end',
                      '_vnf_forget_prompt_showings', '_vnf_prompt_showing',
                      '_vnf_prompt_drawn_action', '_vnf_prompt_context', '_vnf_note_prompt_action',
                      '_vnf_prompt_screen_tags', '_vnf_screen_awaits_return',
                      '_vnf_current_interaction', '_vnf_note_interaction_start',
                      '_vnf_note_interact_core', '_vnf_count_entry_interaction',
                      '_vnf_rollback_came_back', '_vnf_rollback_removed_keys', '_vnf_note_restore_interaction',
                      '_vnf_readable_line', '_vnf_rollback_landing', '_vnf_story_entry_key',
                      '_vnf_note_story_mark', '_vnf_rollback_log_snapshot', '_vnf_story_shown_before',
                      '_vnf_note_choice_rollback_point', '_vnf_record_choice_rollback_point',
                      '_vnf_row_records_choice', '_vnf_is_choice_row')
    pending = list(names)
    while pending:
        used = ref_names.get(pending.pop())
        if used is None:
            continue
        for helper in prompt_helpers:
            if helper in used and helper not in names and helper not in (namespace or {}):
                names.append(helper)
                pending.append(helper)
    if '_vnf_capture_screenshot' in names:
        names.extend(n for n in ('_vnf_frame_png', '_vnf_legacy_screenshot_bytes')
                     if n not in names and n not in (namespace or {}))
    if (any(n in names for n in ('_vnf_frame_png', '_vnf_legacy_screenshot_bytes'))
            and '_vnf_frame_dims' not in names and '_vnf_frame_dims' not in (namespace or {})):
        names.append('_vnf_frame_dims')
    if '_vnf_load_transfer_watchdog' in names and '_vnf_in_engine_after_load' not in names:
        names.append('_vnf_in_engine_after_load')
    if any(name in names for name in ('_vnf_periodic_auto_resolve', '_vnf_make_menu_wrapper')):
        if '_vnf_autoskip_ready' not in names:
            names.append('_vnf_autoskip_ready')
        names.extend(name for name in ('_vnf_refresh_transform_pause_reasons',
                                      '_vnf_collect_button_actions')
                     if name not in names and name not in (namespace or {}))
    if any(name in names for name in ('_vnf_finish_observation', '_vnf_execute_observation', '_vnf_execute_pre_resolve_steps',
                                     '_vnf_complete_pre_resolve_sequence')):
        names.append('_vnf_autoskip_request_blocker')
        if '_vnf_finish_observation' in names and '_vnf_retire_faulted_input' not in names:
            names.append('_vnf_retire_faulted_input')
    if '_vnf_cmd_resync' in names and '_vnf_finish_resync_read' not in names:
        names.extend(name for name in ('_vnf_finish_resync_read', '_vnf_event', '_vnf_thread')
                     if name not in names and name not in (namespace or {}))
    if (any(name in names for name in ('_vnf_note_gameplay_event', '_vnf_note_story_choice'))
            and '_vnf_in_game_menu_context' not in names):
        names.append('_vnf_in_game_menu_context')
    if ('_vnf_periodic_auto_resolve' in names
            and '_vnf_refresh_transform_pause_reasons' not in names):
        names.append('_vnf_refresh_transform_pause_reasons')
    if '_vnf_cmd_act' in names and '_vnf_act_decision_is_current' not in names:
        names.append('_vnf_act_decision_is_current')
    if '_vnf_cmd_act' in names:
        # One check for the first match and the deferred-choice re-resolve.
        names.extend(name for name in ('_vnf_act_row_refusal', '_vnf_control_label_is_prompt')
                     if name not in names and name not in (namespace or {}))
    if "_vnf_execute_native_action_once" in names:
        names.extend(name for name in ("_vnf_begin_native_menu_entry", "_vnf_observe_native_menu_entry")
                     if name not in names)
        names.extend(name for name in _EXECUTOR_DELIVERY_HELPERS
                     if name not in names and name not in (namespace or {}))
    if any(name in names for name in ("_vnf_rollback_wrapper", "_vnf_wrap_log_rollback")):
        names.append("_vnf_record_rollback_restart")
    if any(name in names for name in ("_vnf_cmd_advance", "_vnf_cmd_rewind", "_vnf_cmd_replay")):
        names.append("_vnf_queue_native_command")
    if any(name in names for name in ("_vnf_cmd_replay", "_vnf_execute_native_action_once")):
        # Replay's menu check runs at admission and before execution.
        names.extend(name for name in ("_vnf_replay_refusal", "_vnf_menu_is_current")
                     if name not in names and name not in (namespace or {}))
    if any(name in names for name in ("_vnf_cmd_save", "_vnf_cmd_saves")):
        names.extend(name for name in ("_vnf_escape_save_name", "_vnf_unescape_save_name", "_vnf_quick_save_slot",
                                       "_vnf_quick_save_rotation", "_vnf_quick_save_reserved",
                                       "_vnf_quick_save_write", "_vnf_quick_save_backend_refusal",
                                       "_vnf_save_backend_refusal")
                     if name not in names and name not in (namespace or {}))
    if any(name in names for name in ("_vnf_cmd_save", "_vnf_cmd_saves")):
        # A save checks whose copy it replaces in every save location; the
        # listing marks a slot whose older copies are not all this slot's.
        names.extend(name for name in ("_vnf_save_copies", "_vnf_location_copy", "_vnf_quick_save_plan", "_vnf_quick_save_ambiguity", "_vnf_save_folder_ambiguity",
                                       "_vnf_file_name_text", "_vnf_file_name_folds", "_vnf_copies_owner", "_vnf_hidden_other_copies",
                                       "_vnf_hidden_refused_copy", "_vnf_active_save_locations")
                     if name not in names and name not in (namespace or {}))
    if (any(name in names for name in ("_vnf_cmd_save", "_vnf_cmd_load"))
            and "_vnf_save_root" not in names and "_vnf_save_root" not in (namespace or {})):
        # Debug checkpoints are archived and staged under the run's save root.
        names.append("_vnf_save_root")
    if ("_vnf_other_save_error" in names and "_vnf_hidden_refused_copy" not in names
            and "_vnf_hidden_refused_copy" not in (namespace or {})):
        names.append("_vnf_hidden_refused_copy")
    if (any(name in names for name in ("_vnf_save_owner_kind", "_vnf_quick_save_write"))
            and "_vnf_slot_metadata" not in names and "_vnf_slot_metadata" not in (namespace or {})):
        names.append("_vnf_slot_metadata")
    if (any(name in names for name in ("_vnf_save_owner_kind", "_vnf_save_copies"))
            and "_vnf_save_metadata_owner" not in names and "_vnf_save_metadata_owner" not in (namespace or {})):
        names.append("_vnf_save_metadata_owner")
    if (any(name in names for name in ("_vnf_private_location", "_vnf_install_private_save_guard"))
            and "_vnf_private_save_directory" not in names and "_vnf_private_save_directory" not in (namespace or {})):
        # The private folder is known by its path, also to the constructor guard.
        names.append("_vnf_private_save_directory")
    if "_vnf_screen_command_refusal" in names:
        # One helper decides where the SDK's own key dispatch order is known.
        names.extend(name for name in ("_vnf_key_dispatch_known", "_vnf_key_class_attr",
                                       "_vnf_binding_instance_dict")
                     if name not in names and name not in (namespace or {}))
    if "_vnf_quick_save_write" in names:
        # The rotation checks each active save location's files.
        names.extend(name for name in ("_vnf_quick_save_backend_refusal", "_vnf_engine_cycle_saves", "_vnf_quick_save_rotate",
                                       "_vnf_quick_save_files",
                                       "_vnf_file_save_locations", "_vnf_active_save_locations")
                     if name not in names and name not in (namespace or {}))
    if any(name in names for name in ("_vnf_cmd_load", "_vnf_cmd_saves")):
        # A load without slot picks the newest quick save.
        names.extend(name for name in ("_vnf_quick_load_slot", "_vnf_quick_save_slot", "_vnf_quick_save_rotation")
                     if name not in names and name not in (namespace or {}))
    if any(name in names for name in ("_vnf_cmd_inventory_modify", "_vnf_cmd_stats_modify")):
        # One receipt rule for a debug writer's result.
        names.extend(name for name in ("_vnf_modify_receipt", "_vnf_is_mapping")
                     if name not in names and name not in (namespace or {}))
    if any(name in names for name in ("_vnf_apply_inventory_changes", "_vnf_apply_stats_changes",
                                      "_vnf_modify_receipt")):
        names.extend(name for name in ("_vnf_refusal",) if name not in names and name not in (namespace or {}))
    if any(name in names for name in ('_vnf_drag_render_ready', '_vnf_drag_retire')):
        names.extend(name for name in ('_vnf_drag_render_unconfirmed',)
                     if name not in names and name not in (namespace or {}))
    if '_vnf_verified_save' in names and '_vnf_save_backend_refusal' not in names:
        names.append('_vnf_save_backend_refusal')
    # Ending-event helpers (v3.1): compiled with the functions that call them.
    for caller, helper in (("_vnf_diag_full_restart", "_vnf_main_menu_executing"),
                           ("_vnf_publish_resume_progress", "_vnf_baseline_progress_checks"),
                           ("_vnf_on_label", "_vnf_publish_adapter_ending"),
                           ("_vnf_periodic_progress_check", "_vnf_check_progress_nodes"),
                           ("_vnf_sample_ending_checks", "_vnf_check_progress_nodes"),
                           ("_vnf_check_progress_nodes", "_vnf_publish_adapter_ending"),
                           ("_vnf_detect_context", "_vnf_classify_title_return"),
                           ("_vnf_start_callback", "_vnf_defer_progress_baseline"),
                           # Menu records own their choice setup (menu-context refactor).
                           ("_vnf_periodic_vis_check", "_vnf_bind_menu_setup"),
                           ("_vnf_update_menu_visibility", "_vnf_bind_menu_setup"),
                           ("_vnf_make_menu_wrapper", "_vnf_bind_menu_setup")):
        if caller in names and helper not in names and helper not in (namespace or {}):
            names.append(helper)
    names.extend(shown_input_helpers(names, namespace, _source=source))
    nodes = [_indexed_function(functions, name) for name in names]
    namespace = dict(namespace or {})
    if '_vnf_text_follows_seconds' in names:
        # No adapter declared a surface whose text follows it.
        namespace.setdefault('_vnf_text_follows_rules', [])
    return exec_shim_nodes(nodes, namespace, _source=source)
