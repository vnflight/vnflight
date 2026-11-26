"""Public adjustment metadata must survive numbering and state/wait projection."""

import pytest

from vnflight.action_surface import action_screen_signature
from vnflight.format import (build_state_data, format_state_text, format_wait_text,
                             presented_controls)
from vnflight.handlers import _merge_decision_data, render_tool_result_text
from vnflight.shim_schema import INPUT_OPERATION_FIELDS, shim_payload_error


def slider():
    return dict(id='bar:power', display_label='Power', source='button', screen='panel',
                type='bar', category='adjustments', operations=['adjust'],
                control_id='input:power', units='adjustment_position', value=10,
                range=100, step=5, integer_range=True,
                annotation='position 10 / 100; step 5')


def discovery():
    row = slider()
    return dict(id=row['control_id'], label='Power', screen='panel', layer='screens',
                kind='bar', availability='operable', screen_sensitive=True,
                **{key: row[key] for key in INPUT_OPERATION_FIELDS if key != 'control_id'})


def snapshot():
    rows = [slider(),
            dict(id='key:i', display_label='Key i', screen='panel', source='button',
                 type='key', category='keys'),
            dict(id='continue', display_label='Continue', screen='panel', source='button',
                 type='other', category='other')]
    buttons = [dict(row, label=row['display_label'], _category=row['category']) for row in rows]
    return dict(status='running', game_state=dict(interactions=rows, screen_buttons=buttons,
                                                  input_controls=[discovery()]))


@pytest.mark.parametrize('fmt', ['text', 'json'])
@pytest.mark.parametrize('waiting', [False, True])
@pytest.mark.parametrize('choice_pending', [False, True])
def test_adjust_rows_keep_button_key_prefix_and_operation_metadata(fmt, waiting, choice_pending):
    raw = snapshot()
    if choice_pending:
        raw['pending_request'] = dict(type='choice_request', id='menu', choices=['Choose'],
            full_items=[dict(label='Choose', is_disabled=False)],
            interactions=raw['game_state']['interactions'])
        raw['game_state']['choices'] = ['Choose']
    data = build_state_data(raw)
    if waiting:
        wait = {}
        _merge_decision_data(wait, data)
        result = format_wait_text(wait, fmt=fmt)
    else:
        result = format_state_text(data, fmt=fmt)
    controls = result.get('controls') or presented_controls(data, result)
    labels = ['Choose'] if choice_pending else []
    labels += ['Continue', 'Key i', 'Power']
    assert [(row['number'], row['label']) for row in controls] == list(enumerate(labels, 1))
    row = controls[-1]
    assert {key: row[key] for key in INPUT_OPERATION_FIELDS} == {
        key: slider()[key] for key in INPUT_OPERATION_FIELDS}
    assert result['input_controls'] == [discovery()]
    if fmt == 'text':
        assert 'adjust <N> <position>' in render_tool_result_text(result)
        assert 'discovery only' not in render_tool_result_text(result)


@pytest.mark.parametrize('change', [
    {'operations': ['act']}, {'units': 'percent'}, {'integer_range': 1},
    {'range': 0}, {'step': -1}, {'value': float('nan')}, {'value': True},
])
def test_adjust_schema_rejects_malformed_operable_descriptors(change):
    row = discovery()
    assert shim_payload_error({'input_controls': [row]}) is None
    row.update(change)
    assert shim_payload_error({'input_controls': [row]})


@pytest.mark.parametrize('change', [
    {'operations': ['act', 'adjust']}, {'units': 'percent'}, {'integer_range': None},
    {'control_id': 'not-input'}, {'range': -1}, {'step': float('inf')},
])
def test_adjust_schema_rejects_malformed_numbered_rows(change):
    row = slider()
    assert shim_payload_error({'interactions': [row]}) is None
    row.update(change)
    assert shim_payload_error({'interactions': [row]})


def test_adjust_operation_and_position_are_part_of_surface_identity():
    original = dict(interactions=[slider()])
    for change in ({'operations': []}, {'value': 15}, {'range': 200}, {'control_id': 'input:other'}):
        assert action_screen_signature(original) != action_screen_signature(
            dict(interactions=[dict(slider(), **change)]))


def test_native_action_and_interaction_builders_keep_adjustment_contract():
    from test_shim_static import load_shim_functions
    ns = load_shim_functions('_vnf_build_action_list', '_vnf_build_interactions',
        '_vnf_categorize_action', namespace={
            '_vnf_alias_providers': [], '_vnf_pipeline_shared': {},
            '_VNF_SCREEN_CATEGORIES': {}, '_VNF_NAV_ACTIONS': frozenset(),
            '_VNF_QUICK_FILE_ACTIONS': frozenset(), '_VNF_FILE_SLOT_SCREENS': frozenset(),
            '_vnf_normalize_quotes': lambda text: text})
    row = dict(slider(), label='Power', _category='adjustments', _interaction_type='bar',
               actions=['Bar'], action_strs=['Bar'])
    actions, _ = ns['_vnf_build_action_list']([], [row], [])
    interactions = ns['_vnf_build_interactions'](actions, set_global=False)
    assert interactions[0]['type'] == 'bar'
    assert interactions[0]['annotation'] == row['annotation']
    for key in INPUT_OPERATION_FIELDS:
        assert actions[0][key] == interactions[0][key] == row[key]


def test_transformed_scrape_roundtrip_retains_operation_in_both_publications():
    from screen_snapshot_helpers import snapshot_pipeline, Container, Button, Return
    fixture = snapshot_pipeline()
    original = fixture.ns['_vnf_walk_screen']
    # Seed an already-discovered slider row at the walker boundary. The actual
    # scrape then transforms, rebuilds, builds interactions a second time,
    # publishes through the bridge, and formats the real public surface.
    def walk(widget, data, *args, **kwargs):
        original(widget, data, *args, **kwargs)
        for row in data['buttons']:
            if row['label'] == 'Power':
                row.update({key: slider()[key] for key in INPUT_OPERATION_FIELDS})
                row.update(_interaction_type='bar', _category='adjustments', category='adjustments')
    fixture.ns['_vnf_walk_screen'] = walk
    screen = Container(Button('Continue', Return('continue')), Button('Power', Return('unused')))
    screen.modal = False
    fixture.p.screens['panel'] = screen
    fixture.ns['_vnf_scrape_visible_screens'](force=True)
    for event in fixture.wire:
        if event['type'] not in ('screen_content', 'game_state'):
            continue
        for row in event.get('buttons', event.get('screen_buttons', [])):
            if row['label'] == 'Power':
                assert row['operations'] == ['adjust']
        for row in event.get('interactions', []):
            if row['display_label'] == 'Power':
                assert row['type'] == 'bar' and row['operations'] == ['adjust']
    state = format_state_text(build_state_data(fixture.reader.state()), fmt='json')
    power = next(row for row in state['controls'] if row['label'] == 'Power')
    assert power['operations'] == ['adjust']
    assert power['value'] == 10
