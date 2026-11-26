# Credential activation test migration

The old launch fixture constructed fake open bridges and stored credentials/PIDs in
ClientState. Its lifecycle tests have moved to real HTTP reservations, private
session files and real owned child processes. The assertions below are replaced
because their discovery/authentication contract was intentionally retired; no
production compatibility mode or skipped tests substitute for migration.

| Earlier contract | Replacement coverage |
| --- | --- |
| Inventory scanning, normalized-name collision detection, freeing same-game slots | `test_session_launch`: exact precreated reservation, canonical install identity, foreign same-game slots untouched, own replacement and all-record ownership preflight; a development-only regression suite: shared-state token cannot authorize replacement |
| Shared admin/token/PID fallback and bare stop | `test_session_runtime` and a development-only regression suite: exact session-bound quit, live refusal veto, dead/offline/replaced bridge cleanup, foreign processes survive; raw launch tokens and bare stop refuse |
| Bridge spawn command, readiness, cleanup | `test_mcp_capabilities`, `test_session_runtime`, `test_mcp_session_integration`: environment-only secrets, launched bridge identity, real child cleanup on deadline/provision/client failures, rebind and replacement cleanup |
| Registration detection, receipts, time budget | `test_session_launch`: pending/claimed-but-unready retain records, mismatch fails promptly, ready claim wins old rejection, late matching local failure wins readiness, unrelated receipt ignored, store timeout hint |
| Launch configuration, auto mode, continuation | `test_session_launch`: configuration reaches real bridge, refusal retains live owned process, invalid timeout preflight, canonical alias, continuation reset without credentials |
| Shared launch-file bookkeeping | `test_session_launch`, `test_session_runtime`: durable session intent before spawn, matching environment/handshake, owned cleanup, foreign file preserved, store write preflight, cancelled failed spawn; existing atomic writer tests stay in `test_lib` |

Per-slot authorization means a launch never looks up a foreign unreserved game by
name/PID to diagnose or adopt it. Those old "ambiguous inventory" and "unreserved
registrant" expectations are replaced by refusal before registration and tests
that an unrelated slot remains readable and its process alive. Startup exceptions
now retain an explicit session record rather than manufacturing an unowned slot.

The shim's native registration and the Windows venv launcher are also checked with
real games; those runs supplement, rather than replace, the automated tests.

Migrated old test functions (for review against the parent commit):

- `test_launch_game_ignores_preexisting_same_game_slots_in_replace_mode`
- `test_launch_game_stops_old_pid_after_freeing_replacement_slot`
- `test_launch_game_accepts_normalized_bridge_game_id`
- `test_launch_game_fails_on_normalized_new_slot_collision`
- `test_launch_game_fails_on_exact_plus_normalized_new_slot_collision`
- `test_launch_game_generates_and_persists_owned_bridge_admin_token`
- `test_launch_game_uses_repo_vnflight_script_when_invoked_as_library`
- `test_launch_game_preserves_existing_bridge_pid_for_mixed_launch`
- `test_stop_game_uses_stored_admin_token`
- `test_stop_game_reports_failed_kill_and_preserves_pid`
- `test_launch_game_fails_when_prelaunch_slot_snapshot_unavailable`
- `test_launch_game_does_not_kill_old_pid_before_slot_snapshot`
- `test_launch_game_leaves_new_same_game_registrant_alone_and_proceeds`
- `test_launch_game_passes_slot_token_to_game_env`
- `test_launch_game_refuses_bridge_without_protocol_stamp`
- `test_launch_game_distinguishes_status_timeout_from_protocol_mismatch`
- `test_launch_game_accepts_matching_bridge_protocol_stamp`
- `test_launch_game_kills_bridge_when_readiness_deadline_expires`
- `test_launch_game_kills_only_identified_new_bridge_on_protocol_mismatch`
- `test_launch_game_mints_and_persists_slot_token_without_admin_token`
- `test_launch_game_pushes_per_game_bridge_config`
- `test_launch_game_connect_timeout_is_a_wall_clock_budget`
- `test_launch_game_matches_slot_by_shared_game_dir_not_config_id`
- `test_launch_game_reports_registered_but_unready_slot`
- `test_launch_game_reserves_setup_after_last_connection_poll`
- `test_launch_game_fails_if_required_bridge_config_is_rejected`
- `test_launch_game_does_not_probe_or_kill_partial_launch`
- `test_launch_game_retains_partial_slot_if_requested_mode_is_rejected`
- `test_launch_game_rejects_zero_timeout_before_spawning`
- `test_launch_game_skips_config_push_without_bridge_config`
- `test_stop_game_reports_clean_exit_after_quit`
- `test_stop_game_reports_already_stopped_for_pre_dead_process`
- `test_stop_game_dead_bridge_dead_pid_stays_already_stopped`
- `test_launch_game_writes_launch_file_for_every_launch`
- `test_launch_game_proceeds_when_launch_file_unwritable`
- `test_mediated_launch_refuses_before_teardown_for_readonly_launch_file`
- `test_launch_reports_shim_registration_receipt_without_waiting`
- `test_launch_reports_bridge_owned_registration_rejection_without_receipt`
- `test_launch_final_diagnostic_catches_boundary_registration_failure`
- `test_launch_exact_ready_slot_wins_over_stale_registration_rejection`
- `test_launch_exact_ready_slot_overrides_terminal_bridge_rejection`
- `test_launch_exact_ready_slot_does_not_hide_failed_shim_receipt`
- `test_launch_ready_override_rechecks_receipt_after_slot_read`
- `test_launch_diagnoses_only_owned_unreserved_slot`
- `test_launch_discards_mismatch_absent_from_final_slot_snapshot`
- `test_launch_retains_mismatch_across_failed_slot_reads`
- `test_launch_transient_diagnostic_clears_only_on_authoritative_empty_read`
- `test_launch_timeout_surfaces_retryable_registration_handoff`
- `test_mediated_launch_uses_receipt_pid_for_reservation_diagnostic`
- `test_launch_game_records_launch_file_in_client_state`
- `test_stop_game_cleans_each_launch_with_its_own_token`
- `test_stop_game_preserves_launch_file_without_ownership`
- `test_stop_game_keeps_launch_file_now_owned_by_another_bridge`
- `test_launch_timeout_hint_mentions_install_shim_for_launcher_games`
- `test_stop_game_passes_the_recorded_identity_and_legacy_default`
- `test_stop_game_keeps_a_refused_pid_and_its_identity`
