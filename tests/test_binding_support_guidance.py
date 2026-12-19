"""Support describes evidence without granting or guessing action authority."""
import copy

import pytest
from hypothesis import given, settings, strategies as st

from test_action_binding_revision import surface, current
from vnflight import handlers
from vnflight.presented_table import PresentedTable
from vnflight.client import BridgeClient, actionable_state_snapshot
from vnflight.decision import interaction_fingerprint
from vnflight.shim_schema import shim_payload_error


class Opaque:
    def __call__(self):
        raise AssertionError('refused action must not run')


def public(e):
    client = BridgeClient('http://127.0.0.1:1')
    def get(path, **kw):
        state = e.p.bridge.get_state()
        return 200, {'/state': state, '/screen': {'screen': state['screen']},
                     '/pending': {'pending': state['pending_request']},
                     '/game-state': {'game_state': state['game_state']}}[path]
    client._get = get
    posts = []
    def post(*args, **kw):
        posts.append(args)
        pytest.fail('stale selection must not be submitted')
    client._post = post
    return handlers.HandlerContext(client=client), posts


@pytest.mark.parametrize('target', ['1', 'Use'])
@pytest.mark.parametrize('timeline', [False, True])
def test_actual_producer_public_refusal_keeps_reason_and_conditional_support(target, timeline):
    e, sdk, root, use, effects = surface()
    root.child.action = Opaque(); e.publish()
    row = current(e)
    assert row['binding_support'] == 'identity_only'
    assert interaction_fingerprint(row)['binding_support'] == 'identity_only'
    snap = actionable_state_snapshot(e.p.bridge.get_state())
    # Whole-presentation comparisons stay separate from selected evidence.
    assert 'binding_support' not in snap['screen']['interactions'][0]
    assert 'binding_revision' not in snap['screen']['interactions'][0]
    assert current(e)['binding_support'] == 'identity_only'
    ctx, posts = public(e)
    handlers.handle_state(ctx, {'brief': False})
    assert ctx.client.presented_decision['interactions'][0]['binding_support'] == 'identity_only'
    if target == '1':
        root.child.action = Opaque()
        if timeline: e.ns['_vnf_runtime'].timeline_serial += 1
        else: e.ns['_vnf_build_interactions']([])  # Real withdrawal retires authority; opaque redraw alone no longer does.
        e.publish()
    else:
        original = ctx.client.act_transaction
        def act(*args, **kw):
            root.child.action = Opaque()
            if timeline: e.ns['_vnf_runtime'].timeline_serial += 1
            else: e.ns['_vnf_build_interactions']([])
            e.publish()
            return original(*args, **kw)
        ctx.client.act_transaction = act
    result = handlers.handle_act(ctx, {'target': target, 'wait': False})
    assert result['reason'] == ('stale_numbered_surface' if target == '1' else 'timeline_superseded')
    assert result['binding_support'] == 'identity_only'
    assert 'repeated refusal' in result['binding_guidance']
    assert 'does not identify the cause' in result['binding_guidance']
    assert result['binding_guidance'] in handlers.render_tool_result_text(result)
    assert handlers.strip_internal_result_fields(result)['binding_support'] == 'identity_only'
    assert posts == [] and effects == []


@pytest.mark.parametrize('payload', [None, True, 1, [], {}, 'opaque', ''])
def test_support_ingress_rejects_malformed_optional_metadata(payload):
    assert shim_payload_error({'type': 'game_state', 'interactions': [{'binding_support': payload}]})
    for value in ('snapshot', 'identity_only'):
        assert shim_payload_error({'type': 'game_state', 'interactions': [{'binding_support': value}]}) is None
    assert shim_payload_error({'type': 'game_state', 'interactions': [{}]}) is None


def test_sdk_dictionary_equality_action_reports_its_snapshot_evidence():
    e, sdk, root, _, _ = surface()
    class Declared(sdk.DictEquality, sdk.Action):
        def __init__(self, item): self.item = item
        def __call__(self): pass
    root.child.action = Declared('Potion')
    e.publish()
    row = current(e)
    locator = e.ns['_vnf_runtime'].action_binding_rows[row['id']][2]
    assert locator[13][0] == 'dictionary_action'
    assert row['binding_support'] == 'snapshot'


@settings(max_examples=25, deadline=None)
@given(st.lists(st.sampled_from(['sdk', 'opaque', 'mixed', 'same', 'invalid']), min_size=1, max_size=10))
def test_generated_support_follows_captured_evidence_not_provider_claim(events):
    e, sdk, root, use, _ = surface()
    ns = e.ns
    ns['_vnf_alias_providers'].append((50, lambda rows: [dict(row, binding_support='snapshot') for row in rows]))
    expected = 'snapshot'
    for event in events:
        if event == 'sdk': root.child.action = sdk.Function(use, 'Potion'); expected = 'snapshot'
        elif event == 'opaque': root.child.action = Opaque(); expected = 'identity_only'
        elif event == 'mixed': root.child.action = [sdk.Function(use, 'Potion'), Opaque()]; expected = 'identity_only'
        elif event == 'invalid':
            rows = [dict(id='bad', source='button', binding_support='snapshot', binding_revision=1)]
            ns['_vnf_bind_interaction_revisions'](rows, False)
            assert 'binding_support' not in rows[0] and 'binding_revision' not in rows[0]
            continue
        e.publish()
        row = current(e)
        assert row['binding_support'] == expected
        serial = ns['_vnf_runtime'].action_binding_serial
        rows = [dict(row, _raw_ref=ns['_vnf_runtime']._vnf_interaction_raw_refs[row['id']], binding_support='forged')]
        ns['_vnf_bind_interaction_revisions'](rows, False)
        assert rows[0]['binding_support'] == expected
        assert ns['_vnf_runtime'].action_binding_serial == serial


@pytest.mark.parametrize('reason', ['stale_surface', 'timeline_superseded', 'binding_unproven'])
@pytest.mark.parametrize('nested', [False, True])
def test_terminal_transaction_reason_is_preserved_not_reclassified(reason, nested):
    transaction = dict(action_nonce='n', transaction_state='failed', reason=reason, error='original error')
    result = dict(action_nonce='n', success=False, error='original error')
    if nested: result['wait'] = {'transaction': transaction}
    else: handlers._apply_transaction_to_output(result, transaction)
    call = handlers._ActCall(params={}, target='Use', act_deadline=0,
        expected_interaction={'source': 'button', 'binding_support': 'identity_only'})
    handlers._annotate_binding_support_refusal(result, call)
    assert result['reason'] == reason and result['error'] == 'original error'
    assert result['binding_support'] == 'identity_only'


@pytest.mark.parametrize('row', [{}, {'source': 'choice', 'binding_support': 'identity_only'},
    {'source': 'button', 'binding_support': 'snapshot'}])
def test_unrelated_or_absent_support_has_no_guidance(row):
    result = dict(ok=False, error='unchanged', reason='stale_surface')
    old = copy.deepcopy(result)
    call = handlers._ActCall(params={}, target='x', act_deadline=0, expected_interaction=row)
    assert handlers._annotate_binding_support_refusal(result, call) == old


def test_success_and_other_nonce_do_not_inherit_refusal():
    call = handlers._ActCall(params={}, target='Use', act_deadline=0,
        expected_interaction={'source': 'button', 'binding_support': 'identity_only'})
    success = dict(success=True)
    assert handlers._annotate_binding_support_refusal(success, call) == {'success': True}
    result = dict(ok=False, action_nonce='ours', reason='original',
        wait={'transaction': dict(action_nonce='other', transaction_state='failed', reason='foreign')})
    handlers._annotate_binding_support_refusal(result, call)
    assert result['reason'] == 'original'


@pytest.mark.parametrize('as_json', [False, True])
def test_actual_cli_refusal_without_story_preserves_guidance(monkeypatch, capsys, as_json):
    import json
    from test_cli import FakeClientState, DeadBridgeSession, _wait_args
    from vnflight import cli
    session = DeadBridgeSession()
    monkeypatch.setattr(cli, '_make_session', lambda args, state: session)
    call = handlers._ActCall(params={}, target='Use', act_deadline=0,
        expected_interaction={'source': 'button', 'binding_support': 'identity_only'})
    result = handlers._annotate_binding_support_refusal(
        dict(success=False, reason='timeline_superseded', error='The decision changed.'), call)
    monkeypatch.setattr(cli, 'handle_tool', lambda *args: result)
    assert cli.cmd_act(_wait_args(target='Use', wait=False, timeout=None, json=as_json), FakeClientState()) == 1
    output = capsys.readouterr().out
    if as_json:
        data = json.loads(output)
        assert data['reason'] == 'timeline_superseded'
        assert data['binding_support'] == 'identity_only'
    assert 'repeated refusal' in output and 'binding support' in output


def test_numeric_support_does_not_cross_duplicate_or_different_identity():
    call = handlers._ActCall(params={}, target='1', act_deadline=0, is_numeric=True, idx=1,
        table=PresentedTable(controls=[dict(number=1, source='button', id='one', index=2, label='Use')],
            interactions=[dict(source='button', id='other',
            index=2, display_label='Use', binding_support='identity_only')], stands=True))
    result = dict(ok=False, reason='stale_numbered_surface')
    assert 'binding_support' not in handlers._annotate_binding_support_refusal(result, call)
    rows = call.table.interactions
    rows[0]['id'] = 'one'; rows.append(dict(rows[0]))
    assert 'binding_support' not in handlers._annotate_binding_support_refusal(result, call)


@pytest.mark.parametrize('fault', ['absent', 'index', 'label', 'source', 'supported', 'other_number'])
def test_numeric_guidance_requires_original_selected_canonical_evidence(fault):
    row = dict(source='button', id='one', index=2, display_label='Use',
               binding_support='identity_only')
    call = handlers._ActCall(params={}, target='1', act_deadline=0, is_numeric=True, idx=1,
        table=PresentedTable(controls=[dict(number=1, source='button', id='one', index=2, label='Use')],
            interactions=[dict(row)], stands=True),
        # A copied presentation row cannot substitute for captured canonical evidence.
        read_actionable_snapshot={'screen': {'interactions': [dict(row)]}})
    if fault == 'absent': call.table.interactions = None
    elif fault == 'index': call.table.interactions[0]['index'] = 3
    elif fault == 'label': call.table.interactions[0]['display_label'] = 'Other'
    elif fault == 'source': call.table.interactions[0]['source'] = 'choice'
    elif fault == 'supported': call.table.interactions[0]['binding_support'] = 'snapshot'
    else: call.target = '2'
    result = dict(ok=False, reason='stale_numbered_surface', error='Original refusal')
    before = copy.deepcopy(result)
    assert handlers._annotate_binding_support_refusal(result, call) == before


@pytest.mark.parametrize('target', ['1', 1])
def test_numeric_guidance_survives_resolver_rewrite_without_mutating_evidence(target):
    rows = [dict(source='button', id='one', index=2, display_label='Use',
                 binding_support='identity_only')]
    call = handlers._ActCall(params={}, target=target, act_deadline=0,
        is_numeric=False, idx=None, target_str='one', target_is_interaction_id=True,
        table=PresentedTable(controls=[dict(number=1, source='button', id='one', index=2, label='Use')],
            interactions=rows, stands=True))
    before = copy.deepcopy(rows)
    result = handlers._annotate_binding_support_refusal(
        dict(ok=False, reason='stale_numbered_surface'), call)
    assert result['binding_support'] == 'identity_only'
    assert result['reason'] == 'stale_numbered_surface'
    assert call.expected_interaction is None and rows == before


@pytest.mark.parametrize('mixed', [False, True])
def test_retained_opaque_actual_public_admission_still_executes(mixed):
    e, sdk, root, use, effects = surface()
    # This host fixture supplies the native runner's list dispatch boundary;
    # binding capture, publication, public selection and execution remain real.
    def run(action):
        if isinstance(action, list):
            for item in action:
                run(item)
        else:
            return action()
    e.ns['renpy'].run = run
    class Retained:
        def __call__(self): effects.append('opaque')
    action = Retained()
    root.child.action = [sdk.Function(use, 'Potion'), action] if mixed else action
    e.publish()
    original = current(e)['binding_revision']
    # A new container with the same opaque member preserves its support.
    if mixed: root.child.action = [sdk.Function(use, 'Potion'), action]
    e.publish()
    assert current(e)['binding_revision'] == original
    ctx, _ = public(e)
    handlers.handle_state(ctx, {'brief': False})
    submitted = []
    def post(path, command, **kw):
        submitted.append(command)
        result = e.ns['_vnf_cmd_act']('act', dict(command['args'], nonce=command['nonce']))
        assert not result or result.get('success') is not False
        return 200, dict(ok=True, success=True, action_id=1, transaction_state='accepted', pending=True)
    ctx.client._post = post
    result = handlers.handle_act(ctx, {'target': '1', 'wait': False})
    assert result.get('ok') and len(submitted) == 1
    assert 'binding_guidance' not in result and 'binding_support' not in result
    e.ns['_vnf_execute_native_action_once']()
    assert effects == (['Potion', 'opaque'] if mixed else ['opaque'])
