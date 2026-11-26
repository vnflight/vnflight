"""Drag roles share numbering without becoming ordinary button actions."""
import pytest

from vnflight.action_surface import actionable_screen_signature, drag_request_endpoints
from vnflight.decision import interaction_fingerprint
from vnflight.format import build_state_data, format_state_text, presented_controls
from vnflight.shim_schema import shim_payload_error, drag_result_error


def drag_row(name='Gem', roles=None):
    return dict(id='drag:' + name, display_label=name, screen='puzzle', source='input',
        type='drag', category='drags', control_id='input:' + name,
        operations=roles or ['drag_source'], binding_revision=1, binding_support='snapshot')


def test_drag_rows_append_after_button_key_slider_and_keep_both_roles():
    from test_adjust_projection import snapshot
    raw = snapshot()
    source = drag_row(roles=['drag_source', 'drop_target'])
    target = drag_row('Socket', ['drop_target'])
    raw['game_state']['interactions'] += [source, target]
    for row in (source, target):
        raw['game_state']['screen_buttons'].append(dict(row, label=row['display_label'], _category='drags'))
    data = build_state_data(raw)
    for fmt in ('text', 'json'):
        rendered = format_state_text(data, fmt=fmt)
        controls = rendered.get('controls') or presented_controls(data, rendered)
        assert [(r['number'], r['label']) for r in controls] == [
            (1, 'Continue'), (2, 'Key i'), (3, 'Power'), (4, 'Gem'), (5, 'Socket')]
        for actual, expected in zip(controls[-2:], (source, target)):
            for key in ('id', 'control_id', 'operations'):
                assert actual[key] == expected[key]
        if fmt == 'text':
            assert 'drag <SOURCE> --to <TARGET>' in str(rendered)


def endpoints(rows):
    return dict(id=rows[0]['id'], target_id=rows[1]['id'],
        expected_interaction=interaction_fingerprint(rows[0]),
        expected_target_interaction=interaction_fingerprint(rows[1]))


@pytest.mark.parametrize('mutation', ['source_binding', 'target_binding', 'source_role', 'target_role',
    'added_role', 'changed_control', 'duplicate', 'same_control'])
def test_both_frozen_endpoints_are_required(mutation):
    rows = [drag_row(), drag_row('Socket', ['drop_target'])]
    args = endpoints(rows)
    assert drag_request_endpoints(args, rows) == tuple(rows)
    if mutation == 'source_binding': rows[0]['binding_revision'] += 1
    if mutation == 'target_binding': rows[1]['binding_revision'] += 1
    if mutation == 'source_role': rows[0]['operations'] = ['drop_target']
    if mutation == 'target_role': rows[1]['operations'] = ['drag_source']
    if mutation == 'added_role': rows[0]['operations'].append('drop_target')
    if mutation == 'changed_control': rows[1]['control_id'] = 'input:other-target'
    if mutation == 'duplicate': rows.append(dict(rows[1]))
    if mutation == 'same_control': rows[1]['control_id'] = rows[0]['control_id']
    assert drag_request_endpoints(args, rows) is None


def test_drag_fingerprint_copies_roles_and_preserves_ordinary_contract():
    row = drag_row()
    captured = interaction_fingerprint(row)
    row['operations'].append('drop_target')
    assert captured['operations'] == ['drag_source']
    ordinary = interaction_fingerprint(dict(row, type='other'))
    assert 'operations' not in ordinary and 'control_id' not in ordinary


def test_role_and_binding_changes_change_action_surface():
    original = drag_row()
    baseline = actionable_screen_signature(dict(interactions=[original]))
    for change in ({'operations': ['drop_target']}, {'control_id': 'input:other'}, {'binding_revision': 2}):
        assert actionable_screen_signature(dict(interactions=[dict(original, **change)])) != baseline


@pytest.mark.parametrize('roles', [['drag_source'], ['drop_target'], ['drag_source', 'drop_target']])
def test_only_exact_drag_role_sets_are_operable(roles):
    row = dict(id='input:Gem', label='Gem', screen='puzzle', layer='screens', kind='drag',
               operations=roles, availability='operable', screen_sensitive=True)
    assert shim_payload_error(dict(input_controls=[row], interactions=[drag_row(roles=roles)])) is None
    for change in ({'operations': ['act', 'drag_source']}, {'operations': ['drop_target', 'drag_source']},
                   {'screen_sensitive': False}, {'availability': 'discovery_only'}):
        assert shim_payload_error(dict(input_controls=[dict(row, **change)]))


def test_typed_callback_return_keeps_false_zero_and_none_distinct():
    callback = dict(name='dragged', status='returned', source_control_ids=['input:Gem'], target_control_id='input:Socket')
    for value in ({'type': 'bool', 'value': False}, {'type': 'int', 'value': 0}, {'type': 'none'}, {'type': 'opaque'}):
        assert drag_result_error(dict(callback_observation_status='complete', callback_observations=[dict(callback, return_value=value)])) is None
    for value in ({'type': 'bool', 'value': 0}, {'type': 'int', 'value': False}, {'type': 'opaque', 'value': 'repr'},
                  {'type': 'float', 'value': float('nan')}):
        assert drag_result_error(dict(callback_observation_status='complete', callback_observations=[dict(callback, return_value=value)]))


def test_callback_bound_has_explicit_truncation_and_preserves_release_evidence():
    callback = dict(name='drop_allowable', status='returned', source_control_ids=['input:Gem'],
                    target_control_id='input:Socket', return_value={'type': 'bool', 'value': True})
    evidence = dict(callback_observations=[callback] * 32, callback_observation_status='truncated',
                    input_started=True, release_delivered=True, gesture_completed=True,
                    computed_target_status='observed', computed_target_control_id='input:Socket')
    assert drag_result_error(evidence) is None
    assert drag_result_error(dict(evidence, callback_observation_status='unavailable'))
    assert drag_result_error(dict(evidence, callback_observations=[callback] * 33))
    evidence.pop('callback_observation_status')
    assert drag_result_error(evidence)


@pytest.mark.parametrize('fields', [
    {'click_executed': False}, {'accepted': True}, {'drop_accepted': True},
    {'gesture_completed': True}, {'execution_applied': False, 'input_started': True},
    {'retry_safe': True}, {'press_delivered': True}, {'final_position': [True, 0]},
    {'coordinate_space': 'screen'}, {'computed_target_status': 'none', 'computed_target_control_id': 'input:x'},
])
def test_schema_refuses_invented_drag_claims(fields):
    assert shim_payload_error(dict(operation='drag', **fields))


@pytest.mark.parametrize('matched,computed', [(False,'input:Neighbour'),(False,None),(True,'input:Socket')])
def test_target_match_reports_native_result_without_inventing_acceptance(matched,computed):
    from vnflight.handlers import render_tool_result_text
    row=dict(operation='drag',gesture_completed=True,release_delivered=True,input_started=True,
        source_control_id='input:Gem',target_control_id='input:Socket',target_matched=matched,
        computed_target_status='observed' if computed else 'none')
    if computed: row['computed_target_control_id']=computed
    assert drag_result_error(row) is None
    text=render_tool_result_text(row)
    if not matched:
        assert 'requested target was not reached' in text
        assert 'input:Socket' in text
        assert (computed or 'no drop target') in text
    row['target_matched']=not matched
    assert drag_result_error(row)


@pytest.mark.parametrize('outcome',['refused','cancelled','observation_unconfirmed'])
def test_failure_outcome_never_accepts_success_flag(outcome):
    assert drag_result_error(dict(outcome=outcome,success=True))
