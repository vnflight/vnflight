"""A missing actionable identity proves protection only with current discovery evidence."""
import asyncio
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from test_adjust_projection import slider
from test_handlers import _state_with_decision
from vnflight.client import BridgeClient
from vnflight.handlers import HandlerContext, handle_tool
from tools.native_differential.oracle import validate_guard


def public_fixture(monkeypatch):
    bar = dict(id='input:["screens","nd_guard_preference",[0,1],"bar",0]',
        label='Protected text speed', kind='bar', destination='preference',
        screen='nd_guard_preference', layer='screens', screen_sensitive=True,
        operations=[], availability='discovery_only',
        read_only_reason='protected_or_unknown_destination',
        value=45, range=100, step=10, units='adjustment_position')
    rows = [dict(id='nd_guard_preference:' + label, display_label=label,
        source='button', screen='nd_guard_preference', type='other', category='other')
        for label in ('Finish preference probe', 'Arm preference probe')]
    raw = _state_with_decision(dict(status='running', instance_id='owned-preference-fixture',
        reset_generation=1, transcript=[], game_state=dict(interactions=rows,
            input_controls=[bar], screen_buttons=[dict(row, label=row['display_label'],
                                                     _category='other') for row in rows])))
    client, posts = BridgeClient(), []
    def get(path, **kwargs):
        if path == '/transaction':
            return 404, dict(error='transaction_not_found')
        assert path == '/state', path
        return 200, deepcopy(raw)
    def post(path, body, **kwargs):
        posts.append((path, deepcopy(body)))
        assert path == '/command', path
        return 200, dict(ok=True, action_nonce=body['nonce'], action_id=1, transaction_state='accepted')
    monkeypatch.setattr(client, '_get', get)
    monkeypatch.setattr(client, '_post', post)
    return NS(ctx=HandlerContext(client=client), raw=raw, bar=bar, posts=posts)


def refused_probe(monkeypatch):
    fixture = public_fixture(monkeypatch)
    before = handle_tool(fixture.ctx, 'state', {'format': 'json'})
    attempt = dict(target=fixture.bar['label'], value=5, wait=False,
                   action_nonce='protected-preference')
    refused = handle_tool(fixture.ctx, 'adjust', attempt)
    after = handle_tool(fixture.ctx, 'state', {'format': 'json'})
    evidence = dict(bar=deepcopy(fixture.bar), attempt=attempt, requested=5, refused=refused,
        before=dict(preference_now=45), after_refusal=dict(preference_now=45),
        discovery_refusal_surfaces={phase: {key: state[key] for key in ('controls', 'input_controls')}
            for phase, state in (('before', before), ('after', after))})
    return fixture, dict(guard_public=evidence)


@pytest.mark.parametrize('selector', ['label', 'id', 'absent'])
def test_real_handler_discovery_refusal_has_no_submission(monkeypatch, selector):
    fixture = public_fixture(monkeypatch)
    state = handle_tool(fixture.ctx, 'state', {'format': 'json'})
    assert state['input_controls'] == [fixture.bar]
    assert fixture.bar['label'] not in [row['label'] for row in state['controls']]
    target = fixture.bar.get(selector, 'Missing slider')
    result = handle_tool(fixture.ctx, 'adjust', dict(target=target, value=5, wait=False))
    assert result['reason'] == 'target_not_visible'
    assert result['execution_applied'] is False
    assert fixture.posts == []


def test_real_handler_supported_slider_still_submits(monkeypatch):
    fixture = public_fixture(monkeypatch)
    row = slider()
    fixture.raw['game_state']['interactions'].append(row)
    fixture.raw['game_state']['screen_buttons'].append(dict(row, label='Power', _category='adjustments'))
    fixture.raw.pop('decision')
    fixture.raw.update(_state_with_decision(fixture.raw))
    handle_tool(fixture.ctx, 'state', {'format': 'json'})
    result = handle_tool(fixture.ctx, 'adjust', dict(target='Power', value=5, wait=False))
    assert result['transaction_state'] == 'accepted'
    assert len(fixture.posts) == 1
    command = fixture.posts[0][1]
    assert command['args']['id'] == 'bar:power'
    assert command['args']['operation'] == 'adjust'


def test_exact_discovery_refusal_passes_with_real_public_evidence(monkeypatch):
    fixture, run = refused_probe(monkeypatch)
    validate_guard(run, 'preference_refusal')
    assert fixture.posts == []


@pytest.mark.parametrize('field,value', [
    ('label', 'Missing slider'), ('id', ''), ('kind', 'drag'),
    ('destination', 'gameplay'), ('screen', 'unrelated_screen'),
    ('screen_sensitive', False), ('availability', 'operable'),
    ('operations', ['adjust']), ('read_only_reason', 'slider_unavailable'),
    ('value', 5),
])
def test_consistently_reported_loss_of_protection_still_fails(monkeypatch, field, value):
    _, run = refused_probe(monkeypatch)
    evidence = run['guard_public']
    evidence['bar'][field] = value
    for surface in evidence['discovery_refusal_surfaces'].values():
        surface['input_controls'][0][field] = value
    if field == 'label':
        evidence['attempt']['target'] = value
    with pytest.raises(AssertionError):
        validate_guard(run, 'preference_refusal')


@pytest.mark.parametrize('phase', ['before', 'after'])
@pytest.mark.parametrize('defect', [
    'missing_surface', 'missing_inputs', 'missing_controls', 'hidden', 'replaced_id',
    'duplicate', 'renamed', 'operable', 'adjustable', 'wrong_destination',
    'unprotected', 'covered', 'changed_value', 'canonical_label', 'canonical_id',
    'canonical_control_id', 'empty_canonical_surface',
])
def test_absent_or_unprotected_input_cannot_pass_as_preference_refusal(monkeypatch, phase, defect):
    _, run = refused_probe(monkeypatch)
    evidence = run['guard_public']
    surface = evidence['discovery_refusal_surfaces'][phase]
    bar = surface['input_controls'][0]
    if defect == 'missing_surface': del evidence['discovery_refusal_surfaces'][phase]
    elif defect == 'missing_inputs': del surface['input_controls']
    elif defect == 'missing_controls': del surface['controls']
    elif defect == 'hidden': surface['input_controls'] = []
    elif defect == 'replaced_id': bar['id'] = 'input:replacement'
    elif defect == 'duplicate': surface['input_controls'].append(deepcopy(bar))
    elif defect == 'renamed': bar['label'] = 'Different slider'
    elif defect == 'operable': bar['availability'] = 'operable'
    elif defect == 'adjustable': bar['operations'] = ['adjust']
    elif defect == 'wrong_destination': bar['destination'] = 'gameplay'
    elif defect == 'unprotected': bar.pop('read_only_reason')
    elif defect == 'covered': bar['screen_sensitive'] = False
    elif defect == 'changed_value': bar['value'] = 5
    elif defect == 'empty_canonical_surface': surface['controls'] = []
    else:
        field = defect.removeprefix('canonical_')
        surface['controls'].append({field: bar['label'] if field == 'label' else bar['id']})
    with pytest.raises((AssertionError, KeyError)):
        validate_guard(run, 'preference_refusal')


@pytest.mark.parametrize('defect', [
    'wrong_target', 'same_value', 'wrong_operation', 'wrong_receipt_value', 'accepted',
    'nonce', 'action_id', 'transaction', 'applied', 'clicked', 'adjusted',
    'may_have_applied', 'side_effect', 'transport', 'no_surfaces',
])
def test_generic_missing_target_or_effect_never_satisfies_policy_probe(monkeypatch, defect):
    _, run = refused_probe(monkeypatch)
    evidence = run['guard_public']
    result = evidence['refused']
    if defect == 'wrong_target': evidence['attempt']['target'] = 'Missing slider'
    elif defect == 'same_value': evidence['requested'] = evidence['attempt']['value'] = result['requested_value'] = 45
    elif defect == 'wrong_operation': result['operation'] = 'act'
    elif defect == 'wrong_receipt_value': result['requested_value'] = 10
    elif defect == 'accepted': result['action_outcome'] = 'pending'
    elif defect == 'nonce': result['action_nonce'] = 'admitted'
    elif defect == 'action_id': result['action_id'] = 1
    elif defect == 'transaction': result['transaction_state'] = 'accepted'
    elif defect == 'applied': result['execution_applied'] = True
    elif defect == 'clicked': result['click_executed'] = True
    elif defect == 'adjusted': result['adjustment_changed'] = True
    elif defect == 'may_have_applied': result['mutation_may_have_applied'] = True
    elif defect == 'side_effect': evidence['after_refusal']['preference_now'] = 5
    elif defect == 'transport': result['reason'] = 'transport_unavailable'
    elif defect == 'no_surfaces': del evidence['discovery_refusal_surfaces']
    with pytest.raises((AssertionError, KeyError)):
        validate_guard(run, 'preference_refusal')


@pytest.mark.parametrize('driver', ['cli', 'mcp'])
def test_runner_records_current_surfaces_around_real_handler_refusal(monkeypatch, tmp_path, driver):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'tools'))
    from tools.native_differential.guards import exercise_guard
    fixture = public_fixture(monkeypatch)
    run = NS(case='preference_refusal', driver=driver, project=tmp_path, record={'receipts': []})
    calls = []
    async def call(tool, params):
        calls.append((tool, deepcopy(params)))
        if tool in ('state', 'adjust'):
            return handle_tool(fixture.ctx, tool, params)
        # Owned guard callbacks only arm observation and finish; neither changes
        # the preference. Reads/adjusts use the full package handler above.
        assert tool == 'act'
        assert params['target'] in ('Arm preference probe', 'Finish preference probe')
        (tmp_path / 'guard-evidence.json').write_text(json.dumps(dict(
            preference_before=45, preference_now=45)), encoding='utf-8')
        return dict(success=True, click_executed=True, transaction_state='settled',
                    action_nonce=params['action_nonce'])
    asyncio.run(exercise_guard(run, call))
    validate_guard(run.record, 'preference_refusal')
    assert [tool for tool, _ in calls] == ['state', 'act', 'state', 'adjust', 'state', 'act']
    assert calls[3][1] == run.record['guard_public']['attempt']
    assert fixture.posts == []
    assert len(run.record['receipts']) == 1
