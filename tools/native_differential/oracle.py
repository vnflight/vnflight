"""Independent fixture marks and public receipt checks (no engine imports)."""

def expected_cases(version):
    return ['key_precedence', 'slider_integer'] + (['slider_step'] if int(version.split('.')[0]) >= 7 else []) + ['drag_other', 'drag_restart', 'drag_rebuild', 'drag_cancel', 'drag_disable', 'nvl_absent_fresh', 'nvl_transform_rebuild', 'hover_compound', 'hover_nested', 'hover_escape', 'input_covered_masked', 'disabled_containment', 'binding_retarget', 'preference_refusal', 'skip_policy', 'save_isolation']


def native_escape_may_retain_hover(version):
    # These native-only runs have discarded focus without unfocus. They can
    # also deliver unfocus normally; that is not a native baseline failure.
    return version in ('6.99.12.4.2187', '7.4.11.2266', '7.5.2.22081402',
                       '8.0.3.22090809')


def semantic_marks(document, selected=None):
    rows = document['cases']
    expected = expected_cases(document['version'])
    if selected is not None:
        assert selected in expected
        expected = [selected]
    assert [r['case'] for r in rows] == expected
    result = []
    for row in rows:
        assert row['complete'] is True, row
        case = row['case']
        if case in ('key_precedence', 'disabled_containment'):
            assert row['returned'] == 'top_last' and row['events'] == [['key', 'top_last']], row
        elif case == 'binding_retarget':
            assert row['returned'] == 'used_Herb' and row['events'] == [['rebound', 'Herb'], ['used', 'Herb']], row
        elif case == 'preference_refusal':
            assert row['returned'] == 'preference_done' and row['events'] == [['preference_unchanged', True]], row
        elif case == 'skip_policy':
            assert row['returned'] == 'skip_done', row
            assert row['events'] == [['skipping', None], ['skipping', None], ['skipping', None], ['skipping', 'slow'], ['skipping', None]], row
            assert row['skip_calls'] == [[3, 'slow'], [4, None]], row
        elif case == 'save_isolation':
            assert row['returned'] == 'isolation_done', row
            assert row['events'] == [['isolated', True], ['exists', True], ['count', 1]], row
        elif case == 'input_covered_masked':
            assert row['returned'] == 'input_done' and row['events'] == [['password', True], ['next', True]], row
            assert row['main_menu_seen'] is True and row['preferences_seen'] is True, row
            assert row['input_completions'] == 2, row
            assert row['mask_supported'] is (not document['version'].startswith('6.')), row
        elif case.startswith('hover_'):
            assert row['returned'] == 'hover_done', row
            unhovered = ((0, 1) if case == 'hover_escape' and document.get('driver') == 'native'
                         and native_escape_may_retain_hover(document['version']) else (1,))
            assert any(row['events'] == [['hovered', 1], ['unhovered', count], ['selected', 1], ['child_seen', True]]
                       for count in unhovered), row
        elif case.startswith('nvl_'):
            assert row['returned'] == 5 and row['events'] == [['stimulus', case]], row
        elif case.startswith('slider'):
            value = 65 if case == 'slider_step' else 64
            assert row['returned'] == 'slider_done', row
            callbacks = [['changed', value]]
            if int(document['version'].split('.')[0]) >= 7:
                callbacks.append(['released', value])
            assert row['events'] == callbacks, row
        elif case == 'drag_disable':
            assert row['returned'] == 'drag_disabled_done', row
            assert row['events'] == [['dragged', ['Gem'], 'Other socket']], row
            assert row['position'] == [480,80] and row['pointer_clean'], row
        elif case in ('drag_cancel', 'drag_rebuild'):
            assert row['stimulus'] == case and row['events'] == [], row
            assert row['returned'] == ('drag_cancelled' if case == 'drag_cancel' else 'drag_rebuilt'), row
            # Native end_interaction can leave a stale grab. The shim must
            # release its synthetic pointer even when native cleanup does not.
            if document['driver'] != 'native' or case != 'drag_cancel':
                assert row['pointer_clean'], row
        else:
            assert row['returned'] == 'drag_done', row
            assert row['events'] == [['dragged', ['Gem'], 'Other socket'], ['dropped', ['Gem'], 'Other socket']], row
            assert row['position'] == [480, 80] and row['pointer_clean'], row
            if case == 'drag_restart':
                assert row['stimulus'] == case and row['pointer_clean'], row
        # Driver provenance is checked separately; the semantic comparison is
        # the game's result and callbacks, common to native/CLI/MCP.
        projected = {k: v for k, v in row.items() if k not in (
            'quick_menu_present', 'pointer_clean', 'native_activations', 'timer_policy',
            'native_input_submissions', 'native_input_ledger')}
        if case == 'hover_escape':
            # Counts above remain strict. Synthetic ownership must release even
            # on engines whose native focus was discarded without unfocus.
            projected['events'] = [event for event in row['events'] if event[0] != 'unhovered']
        result.append(projected)
    return result


def check_receipt(case, body, nonce, controls):
    if case == 'skip_policy':
        assert body.get('success') is True and body.get('skipping') is False, body
        return body
    if case == 'input_covered_masked':
        assert body.get('success') is True and body.get('confirmed') is True, body
        assert not body.get('input_pending') and not body.get('error'), body
        return body
    receipt = body.get('transaction') or body
    assert receipt.get('action_nonce') == nonce, receipt
    cancelled = case in ('drag_disable', 'drag_cancel', 'drag_rebuild')
    assert receipt.get('transaction_state') == ('failed' if cancelled else 'settled'), receipt
    assert not any(receipt.get(k) for k in ('pending', 'execution_pending', 'admission_pending')), receipt
    if case.startswith('hover_'):
        assert receipt.get('success') is not False, receipt
    else:
        assert receipt.get('success') is (not cancelled), receipt
    if cancelled:
        assert receipt.get('execution_applied') is True and receipt.get('retry_safe') is False, receipt
        assert receipt.get('release_delivered') is (case == 'drag_disable'), receipt
        assert receipt.get('gesture_completed') is False, receipt
        if case == 'drag_disable':
            assert receipt.get('reason') == 'drag_disabled' and receipt.get('outcome') == 'observation_unconfirmed', receipt
        else:
            assert receipt.get('reason') in ('drag_widget_changed', 'drag_grab_lost', 'drag_owner_unavailable', 'drag_group_unavailable'), receipt
        assert receipt.get('cleanup_status') in ('retained', 'owner_gone', 'not_needed'), receipt
        return receipt
    if case == 'key_precedence':
        assert receipt.get('binding_validation') == 'matched', receipt
    elif case.startswith('hover_') or case in ('binding_retarget', 'preference_refusal', 'save_isolation'):
        assert receipt.get('click_executed') is True, receipt
    elif case.startswith('nvl_'):
        assert receipt.get('success') is True, receipt
    elif case.startswith('slider'):
        assert receipt.get('requested_value') == 64, receipt
        assert receipt.get('applied_value') == (65 if case == 'slider_step' else 64), receipt
    else:
        assert receipt.get('release_delivered') is True and receipt.get('gesture_completed') is True, receipt
        assert receipt.get('target_matched') is False, receipt
        assert receipt.get('target_control_id') == controls['Socket']['control_id'], receipt
        assert receipt.get('computed_target_control_id') == controls['Other socket']['control_id'], receipt
        callbacks = receipt.get('callback_observations', [])
        assert [r['name'] for r in callbacks] == ['dragged', 'dropped'], receipt
        assert all(r['status'] == 'returned' for r in callbacks), receipt
        assert callbacks[-1]['return_value'] == {'type': 'str', 'value': 'drag_done'}, receipt
    return receipt


def validate_native(run, selected=None):
    """A cached baseline must meet the same native oracle as a fresh run."""
    native = run['marks']
    assert native.get('profile_restored') is True
    assert native['shim_present'] is False
    assert run['cleanup']['owned_process_cleanup_verified'] is True
    assert not any(run.get(k) for k in ('error', 'traceback.txt', 'errors.txt'))
    baseline = semantic_marks(native, selected)
    if selected == 'disabled_containment':
        validate_containment(run)
    if selected and selected.startswith('nvl_'):
        # Selection must come from the fixture's tagged native Enter. A host
        # controller/named event can select a visible row before the driver;
        # matching a return value alone would not establish this oracle.
        for case in native['cases']:
            activations = case.get('native_activations', [])
            assert len(activations) == 1, activations
            assert activations[0] == dict(value=5, test_event=True, key=13,
                eventnames=None, controller=None, phase=2), activations
        validate_nvl_evidence(run, selected, native['version'])
    assert all(r.get('quick_menu_present') is True for r in native['cases'])
    return baseline


def validate_nvl_evidence(run, selected, version):
    evidence = run['nvl_evidence']
    rebuilt = [r for r in evidence if r['event'] == 'rebuilt']
    assert len(rebuilt) == 1, evidence
    # SDK6 retains its Adjustment across the temporary disappearance.
    # That case is compatibility coverage, not fresh-adjustment evidence.
    expected_fresh = selected == 'nvl_transform_rebuild' or not version.startswith('6.')
    assert rebuilt[0]['fresh_adjustment'] is expected_fresh, evidence
    if selected == 'nvl_absent_fresh':
        assert any(r['event'] == 'absent' for r in evidence), evidence


def compare_runs(runs, selected=None):
    if selected == 'disabled_containment':
        return compare_containment(runs)
    assert set(runs) == {'native', 'cli', 'mcp'}
    native = runs['native']['marks']
    baseline = validate_native(runs['native'], selected)
    if selected == 'save_isolation':
        assert all(run['player_multipersistent_unchanged'] is True for run in runs.values())
        for driver in ('cli', 'mcp'):
            assert runs[driver]['source_game_unchanged'] is True, 'Shared game inputs were written'
            assert runs[driver]['private_compilation_present'] is True, 'Private compilation was not exercised'
    for driver in ('cli', 'mcp'):
        run = runs[driver]
        if selected and selected.startswith('nvl_'):
            validate_nvl_evidence(run, selected, native['version'])
        if selected and selected.startswith('hover_'):
            assert all(row.get('timer_policy') == dict(mode='real_time', start='shown')
                       for row in run['marks']['cases']), run['marks']
            assert run['hover_before_finish']['unhovered'] == 1, run['hover_before_finish']
        if selected in ('binding_retarget', 'preference_refusal'):
            validate_guard(run, selected)
        if selected == 'skip_policy':
            steps = run['receipts'][0]['steps']
            assert [r.get('success') for r in steps] == [False, False, False, True, True], steps
            assert all(r.get('reason') == 'skipping_disabled_by_game' for r in steps[:2]), steps
            assert steps[2].get('reason') == 'skip_unseen_text', steps
        if selected == 'input_covered_masked':
            evidence = run['input_public']
            assert evidence['covered']['pending']['covered'] is True
            accepted = evidence['accepted']
            assert accepted.get('accepted') is True and accepted.get('input_pending') is True
            assert accepted.get('confirmed') is False and accepted.get('success') is not True
            assert not accepted.get('error')
            assert (evidence['resumed'].get('pending') or {}).get('prompt') != 'Owned password?'
            assert evidence['public_responses_checked'] >= 8
            if native['version'].startswith('6.'):
                assert evidence['masked_responses_checked'] == 0
            else:
                assert evidence['masked_responses_checked'] >= 8
                import json
                serialized = json.dumps(evidence)
                assert 'default-secret' not in serialized and 'submitted-secret' not in serialized
        assert run['marks']['shim_present'] is True
        assert run['marks'].get('profile_restored') is True
        assert run['template_source_sha256'] == runs['native']['template_source_sha256']
        assert run['marks']['version'] == native['version']
        assert semantic_marks(run['marks'], selected) == baseline, driver
        assert len(run['receipts']) == len(baseline)
        for row, operation in zip(baseline, run['receipts']):
            assert operation['case'] == row['case']
            check_receipt(row['case'], operation['body'], operation['nonce'], operation['controls'])
            if row['case'] == 'drag_rebuild':
                attempts = operation['confirmation_attempts']
                assert 1 <= len(attempts) <= 2
                assert attempts[-1]['success'] is True and attempts[-1]['click_executed'] is True
                assert attempts[-1]['transaction_state'] == 'settled'
                for refused in attempts[:-1]:
                    assert refused['reason'] == 'admission_revoked_before_dispatch'
                    assert not refused.get('execution_applied') and not refused.get('click_executed')
            if row['case'] == 'slider_integer' and native['version'].startswith('6.'):
                confirm = operation['confirmation']
                assert confirm['success'] is True and confirm['transaction_state'] == 'settled'
                assert confirm['click_executed'] is True and confirm['action_nonce'] != operation['nonce']
        assert run['quick_menu_seen'] is True
    assert all(run['cleanup']['owned_process_cleanup_verified'] for run in runs.values())
    assert all(not any(run.get(k) for k in ('error', 'traceback.txt', 'errors.txt')) for run in runs.values())
    result = dict(version=native['version'], cases=len(baseline), drivers=3, passed=True)
    if selected == 'input_covered_masked' and native['version'].startswith('6.'):
        result['capability_limits'] = ['SDK6 native input has no mask support; covered-input lifecycle verified without masking']
    if selected == 'hover_escape' and ['unhovered', 0] in native['cases'][0]['events']:
        result['native_differences'] = [dict(callback='unhovered', native=0, shim=1,
            reason='Synthetic hover ownership releases; this engine discards native focus without unfocus')]
    return result


def _validate_protected_discovery_refusal(evidence, refused):
    """Discovery rows have no resolver identity; prove that exact policy boundary."""
    bar = evidence['bar']
    assert bar.get('id') and bar.get('label') == 'Protected text speed', bar
    assert bar.get('kind') == 'bar' and bar.get('destination') == 'preference', bar
    assert bar.get('screen') == 'nd_guard_preference' and bar.get('screen_sensitive') is True, bar
    assert bar.get('availability') == 'discovery_only' and bar.get('operations') == [], bar
    assert bar.get('read_only_reason') == 'protected_or_unknown_destination', bar
    assert bar.get('value') == evidence['before']['preference_now'], bar
    attempt = evidence['attempt']
    assert attempt.get('target') == bar['label'] and attempt.get('value') == evidence['requested'], attempt
    assert refused.get('operation') == 'adjust' and refused.get('requested_value') == attempt['value'], refused
    assert refused.get('action_outcome') == 'refused', refused
    assert not any(refused.get(key) for key in (
        'action_nonce', 'action_id', 'transaction_state', 'mutation_may_have_applied')), refused
    surfaces = evidence['discovery_refusal_surfaces']
    for phase in ('before', 'after'):
        surface = surfaces[phase]
        inputs, controls = surface.get('input_controls'), surface.get('controls')
        assert isinstance(inputs, list) and isinstance(controls, list), surface
        assert [row for row in inputs if row.get('id') == bar['id']] == [bar], surface
        assert len([row for row in inputs if row.get('label') == bar['label']]) == 1, surface
        assert not any(row.get('label') == bar['label'] or row.get('id') == bar['id']
                       or row.get('control_id') == bar['id'] for row in controls), surface
        assert {'Arm preference probe', 'Finish preference probe'} <= {
            row.get('label') for row in controls if not row.get('disabled')}, surface


def validate_guard(run, case):
    evidence = run['guard_public']
    body = evidence['refused']
    refused = body.get('transaction') or body
    assert refused.get('success') is False or refused.get('ok') is False or refused.get('error'), refused
    assert not refused.get('execution_applied') and not refused.get('click_executed'), refused
    before, after = evidence['before'], evidence['after_refusal']
    if case == 'binding_retarget':
        assert refused.get('reason') == 'binding_changed', refused
        assert before['item'] == before['rendered_item'] == 'Potion' and before['used'] == [], before
        assert evidence['changed']['item'] == evidence['changed']['rendered_item'] == 'Herb'
        assert after['used'] == [], after
    else:
        if refused.get('reason') == 'target_not_visible':
            _validate_protected_discovery_refusal(evidence, refused)
        else:
            assert refused.get('reason') in ('unsupported_operation', 'protected_preference'), refused
        assert evidence['bar']['operations'] == [] and evidence['bar']['read_only_reason']
        assert evidence['requested'] != before['preference_now']
        assert before['preference_now'] == after['preference_now']
        assert not refused.get('adjustment_changed')


def validate_containment(run):
    assert run['network_attempts'] == [], run['network_attempts']
    assert run['launch_unchanged'] is True
    assert run['private_save_written'] is True and run['private_persistent_written'] is True
    assert run['receipts'] == [], 'Disabled runs are native-input observations, not agent actions'
    row = run['marks']['cases'][0]
    assert row['shim_enabled'] is False and row['save_directory_preserved'] is True and row['saved'] is True
    assert row['pointer_clean'] is True and row['quick_menu_present'] is True
    assert set(row['preferences']) == {'text_cps', 'afm_time', 'afm_enable', 'skip_unseen', 'transitions'}


def compare_containment(runs):
    assert set(runs) == {'native', 'disabled'}
    baseline = validate_native(runs['native'], 'disabled_containment')
    disabled = runs['disabled']
    validate_containment(disabled)
    assert disabled['marks']['shim_present'] is True and disabled['marks']['profile_restored'] is True
    assert disabled['marks']['driver'] == 'disabled'
    assert disabled['marks']['version'] == runs['native']['marks']['version']
    assert semantic_marks(disabled['marks'], 'disabled_containment') == baseline
    assert disabled['template_source_sha256'] == runs['native']['template_source_sha256']
    assert disabled['cleanup']['owned_process_cleanup_verified'] is True
    assert not any(disabled.get(k) for k in ('error', 'traceback.txt', 'errors.txt'))
    return dict(version=disabled['marks']['version'], cases=1, drivers=2, passed=True,
                comparison='native_vs_disabled', agent_operations=0)


def check_discovery_runs(runs, case, reason):
    """A declared capability limit is a skip, never an equivalent-input pass."""
    assert case in ('drag_other', 'drag_restart', 'drag_rebuild', 'drag_cancel', 'drag_disable')
    assert reason == 'drag_engine_version_unproven'
    assert set(runs) == {'native', 'cli', 'mcp'}
    native = runs['native']['marks']
    validate_native(runs['native'], case)
    for driver in ('cli', 'mcp'):
        run = runs[driver]
        assert run['marks']['version'] == native['version'] and run['marks']['shim_present'] is True
        rows = run['discovery_controls']
        assert {r['label'] for r in rows} == {'Gem', 'Socket', 'Other socket'} and len(rows) == 3
        assert all(r.get('operations') == [] and r.get('read_only_reason') == reason for r in rows)
        assert run['receipts'] == []
        refusal = run['discovery_refusal'].get('transaction') or run['discovery_refusal']
        assert refusal.get('success') is False or refusal.get('ok') is False, refusal
        assert refusal.get('reason') in ('unsupported_operation', 'numbered_surface_not_presented', 'drag_target_unavailable'), refusal
        if refusal['reason'] == 'numbered_surface_not_presented':
            assert run.get('discovery_surface') == [], 'An absent-surface refusal requires a captured empty surface'
        if refusal['reason'] == 'drag_target_unavailable':
            surface = run.get('discovery_surface')
            assert isinstance(surface, list) and not any(r.get('label') in ('Gem', 'Socket', 'Other socket') for r in surface), surface
        assert not any(refusal.get(key) for key in ('execution_applied', 'input_started', 'press_delivered', 'release_delivered', 'gesture_completed')), refusal
        marks = run['marks']['cases']
        assert len(marks) == 1 and marks[0]['case'] == case
        assert marks[0]['complete'] is False and marks[0]['events'] == []
        assert run['template_source_sha256'] == runs['native']['template_source_sha256']
    assert all(run['cleanup']['owned_process_cleanup_verified'] for run in runs.values())
    assert all(not any(run.get(k) for k in ('error', 'traceback.txt', 'errors.txt')) for run in runs.values())
    return dict(skipped=reason, discovery_verified=True, version=native['version'], drivers=3, cases=1)
