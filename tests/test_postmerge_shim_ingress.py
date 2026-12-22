import pytest
from hypothesis import given, settings, strategies as st, HealthCheck
from test_bridge_http import provisioned_bridge, _assign_slot


@settings(max_examples=35, deadline=None)
@given(ids=st.dictionaries(st.integers(min_value=1,max_value=4),
                          st.one_of(st.text(max_size=12),st.integers()),max_size=4))
def test_real_shim_mixed_choice_emitter_obeys_wire_contract(ids):
    import ast
    import copy
    from test_shim_static import parse_shim_python, load_shim_functions, menu_choice_request_projection
    from vnflight.shim_schema import shim_payload_error
    tree = parse_shim_python()
    branch = menu_choice_request_projection(tree)
    ns=load_shim_functions('_vnf_text', '_vnf_wire_row', '_vnf_build_interactions', namespace={
        '_vnf_categorize_action': lambda action: 'choice', '_vnf_alias_providers': [],
        '_vnf_normalize_quotes': lambda text: text,
        'choice_labels':['Warm greeting','A nod','Ask about the road','Leave']})
    actions = [dict(label=label, source='choice', index=index,
                    **({'id': ids[index]} if index in ids else {}))
               for index, label in enumerate(ns['choice_labels'], 1)]
    ns['_menu_interactions'] = ns['_vnf_build_interactions'](actions, set_global=False)
    exec(compile(ast.Module(body=[copy.deepcopy(branch)],type_ignores=[]),'shim-emitter','exec'),ns)
    request={'type':'choice_request','id':'menu','choices':ns['_choices_for_event']}
    for payload in (request, {'type':'command_result','command':'back','pending_request':request},
                    {'type':'load_ready','pending_request':request}):
        assert shim_payload_error(payload) is None


@pytest.mark.parametrize('fields', [
    {'modal_overlay_screens':5}, {'stats':5}, {'button_categories':{'map':5}},
    {'screen_buttons':[{'screen':None}]}, {'screen_buttons':[{'actions':5}]},
    {'interactions':[{'action_strs':5}]}, {'overlay_texts_by_screen':{'map':5}},
])
def test_reader_critical_shapes_are_rejected_before_storage(provisioned_bridge,fields):
    slot=_assign_slot(provisioned_bridge)
    assert provisioned_bridge.post('/'+str(slot)+'/event',dict(type='game_state',**fields))[0]==400
    assert provisioned_bridge.get('/'+str(slot)+'/state')[0]==200


@settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(field=st.sampled_from(['choices', 'full_items', 'interactions', 'screen_buttons']),
       value=st.one_of(st.integers(), st.booleans(), st.none(), st.text(), st.dictionaries(st.text(), st.integers())))
def test_rejected_request_never_poisoned_slot(provisioned_bridge, field, value):
    if not hasattr(provisioned_bridge, '_hardening_slot'):
        provisioned_bridge._hardening_slot = _assign_slot(provisioned_bridge)
    prefix = '/'+str(provisioned_bridge._hardening_slot)
    good = {'id': 'valid', 'type': 'choice_request', 'choices': ['Stay', 'Leave']}
    assert provisioned_bridge.post(prefix+'/request', good)[0] == 200
    assert provisioned_bridge.post(prefix+'/request', dict(good, **{field:value}))[0] == 400
    code, state, _ = provisioned_bridge.get(prefix+'/state')
    assert code == 200
    assert state['pending_request']['choices'] == ['Stay', 'Leave']


def test_unexpected_handler_error_returns_json_without_poisoning_connection(provisioned_bridge, monkeypatch):
    slot = _assign_slot(provisioned_bridge)
    state = provisioned_bridge.manager.get(slot)
    with monkeypatch.context() as patch:
        patch.setattr(state, 'get_state', lambda: 1/0)
        code, result, _ = provisioned_bridge.get('/'+str(slot)+'/state')
        assert code == 500 and result['error'] == 'internal_error'
    assert provisioned_bridge.get('/'+str(slot)+'/state')[0] == 200


@settings(max_examples=35, deadline=None)
@given(identity=st.one_of(st.integers(), st.text(max_size=20)),
       annotation=st.one_of(st.integers(), st.text(max_size=20)),
       category=st.one_of(st.integers(), st.text(max_size=20)))
def test_real_interaction_builder_normalizes_adapter_wire_rows(identity, annotation, category):
    from test_shim_static import load_shim_functions
    from vnflight.shim_schema import shim_payload_error
    ns = load_shim_functions('_vnf_build_interactions', namespace={
        '_vnf_categorize_action': lambda action: 'choice',
        '_vnf_alias_providers': [], '_vnf_normalize_quotes': lambda text: text})
    actions = [dict(id=identity, label='Go', source='choice', index=1,
                    annotation=annotation, _category=category)]
    rows = ns['_vnf_build_interactions'](actions, set_global=False)
    assert isinstance(rows[0]['id'], str)
    assert actions[0]['interaction_id'] == rows[0]['id']
    assert shim_payload_error(dict(type='choice_request', id='request',
                                   choices=['Go'], interactions=rows)) is None
    assert shim_payload_error(dict(type='game_state', interactions=rows)) is None


def test_adapter_ids_that_normalize_equal_still_get_distinct_identities():
    from test_shim_static import load_shim_functions
    ns = load_shim_functions('_vnf_build_interactions', namespace={
        '_vnf_categorize_action': lambda action: 'choice',
        '_vnf_alias_providers': [], '_vnf_normalize_quotes': lambda text: text})
    actions = [dict(id=identity, label='Go', source='choice', index=i)
               for i, identity in enumerate((7, '7'), 1)]
    rows = ns['_vnf_build_interactions'](actions, set_global=False)
    assert [row['id'] for row in rows] == ['7', '7#2']
    assert [row['interaction_id'] for row in actions] == ['7', '7#2']


@settings(max_examples=40, deadline=None)
@given(field=st.sampled_from(['aliases', 'action_strs', 'action_names']),
       value=st.one_of(st.none(), st.text(max_size=20), st.lists(st.text(max_size=10), max_size=5)))
def test_wire_list_fields_preserve_whole_strings_and_accept_null(field, value):
    from test_shim_static import load_shim_functions
    ns = load_shim_functions('_vnf_wire_row')
    original = {field: value, 'id': 'row'}
    result = ns['_vnf_wire_row'](original)
    expected = [] if value is None else [value] if isinstance(value, str) else value
    assert result[field] == expected
    assert original[field] == value
    assert result[field] is not value
