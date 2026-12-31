"""Field ownership for a delayed reset. Transport and storage stay live."""

RESET_FIELDS = {
    'clear': frozenset("""
        _log_buffer requests_by_id
        _delivered_source_events _source_high_water _target_occurrences
    """.split()),
    'read_clear': frozenset("""
        transcript _delivered_command_result_nonces
    """.split()),
    'rewrite': frozenset("""
        _act_transactions _recent_command_nonces _input_results pending_commands
        _restoration_invalidations _load_applied_receipts _rewind_landings
    """.split()),
    'replace': frozenset("""
        _active_action_nonce _last_settled_action_nonce _last_settled_at _post_settle_events
        _shim_timeline_serial _shim_interaction_owner transcript_floor transcript_floor_reason event_counter
        anomaly_flag restoration _back_epoch pending_request pending_action current_context
        latest_screenshot latest_screenshot_capture_id _requested_frame _visual_history _reported_see_visuals current_screen _snapshot_texts
        _passive_overlay_signature _passive_overlay_rows _passive_overlay_rows_by_screen
        _passive_overlay_generations _passive_overlay_row_seqs
        _passive_overlay_row_seqs_by_screen _passive_overlay_resume_pending
        _passive_overlay_resume_first_snapshot _passive_overlay_resume_rows
        _passive_overlay_resume_rows_by_screen _passive_overlay_resume_generations
        _passive_overlay_resume_row_seqs _passive_overlay_resume_row_seqs_by_screen
        current_game_state _title_hold _live_progress _progress_positions _live_progress_current _progress_capture_suspended
        status end_reason _process_knowledge _gameplay_seen _start_pending reset_generation
        _generation_first_seq inventory_version current_inventory _slot_phase
        _log_buffer_overflow_noted _log_file _log_path _log_full_surface _passive_store _rewind_capture
        _rewind_awaiting
    """.split()),
    'keep': frozenset("""
        _lock _durability _acceptance_tickets _snapshot_tickets _event_tickets _client_reset_receipts
        _transaction_read_pins instance_id _storage_dir game_pid game_process game_process_lifetime shim_protocol_version
        registration_launch_id process_verified registered_at _max_transcript _shim_transport
        _target_occurrence_serial
        _back_dispatch_serial _command_replay_epoch _command_replay_floor _command_timeline_floor
        _command_settings_floor
        timeline_boundary _seen_restorations slot_id game_id
        _next_action_id _offloaded_transaction_nonces _transaction_log_path
        _transaction_seal_id _sealed_transactions _terminal_stage _transaction_log_lock
        _transaction_event_backlog _journal_health_lock _journal_failures _journal_attempt _journal_error
        _transaction_journal_epoch _transaction_rewrite_floor _next_journal_maintenance_at _transaction_ack_lock
        _transaction_snapshot_lock _transaction_snapshot_backlog _act_submit_lock
        _event_ingest_lock _shim_delivery_lock _last_shim_command_poll_at
        _generation_fence _generation_fence_lock auto_advance auto_advance_delay
        infer_endings _staged_closure _closure_published _log_write_lock _published_inventory
        _last_lease_stamp
    """.split()),
}

RESET_POLICY = {name: policy for policy, names in RESET_FIELDS.items() for name in names}
