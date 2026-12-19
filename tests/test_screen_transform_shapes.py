"""Malformed adapter frames cannot poison the native scrape merge."""
import ast
import copy
import traceback
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions, parse_shim_python, function_node


def pipeline(*transforms, controls=()):
    return load_shim_functions('_vnf_apply_screen_transforms', namespace={
        '_vnf_screen_transforms': list(enumerate(transforms)),
        '_VNF_CONTROL_EXCEPTIONS': controls, '_vnf_tb_module': traceback,
        '_vnf_log': lambda message: None, '_vnf_dump_log_ring': lambda reason: None})


def frame():
    return [dict(_tag='say', texts=['Hello'], choices=[], value_map={}, buttons=[])]


def merge(rows):
    source = function_node(parse_shim_python(), '_vnf_scrape_visible_screens')
    loop = next(node for node in ast.walk(source) if isinstance(node, ast.For)
                and isinstance(node.target, ast.Name) and node.target.id == 'scr_data'
                and isinstance(node.iter, ast.Name) and node.iter.id == 'per_screen')
    ns = dict(per_screen=rows, all_data=dict(texts=[], choices=[], value_map={}, buttons=[]),
              _text_sources=[], categorized_texts={}, scraped_screens=[], modal_screens=[],
              _overlay_active=False, _active_overlays=[], _suppress_menu_buttons=False,
              _vnf_overlay_screens=set(), _vnf_passive_overlay_screens=set(),
              _vnf_menu_screens=set(), renpy=NS(store=NS(main_menu=False)))
    exec(compile(ast.Module(body=[copy.deepcopy(loop)], type_ignores=[]), '<real-merge>', 'exec'), ns)
    return ns['all_data']


def test_summary_screen_with_omitted_containers_survives_real_merge():
    def summary(rows):
        rows.append(dict(_tag='hud_summary', texts=['Gold: 42'], buttons=[]))
        return rows
    ns = pipeline(summary)
    rows = ns['_vnf_apply_screen_transforms'](frame())
    assert merge(rows)['texts'] == ['Hello', 'Gold: 42']
    assert rows[-1]['choices'] == [] and rows[-1]['value_map'] == {}


@pytest.mark.parametrize('field,value', [('texts', None), ('choices', None),
    ('buttons', ['not a button']), ('value_map', []), ('_tag', None),
    # Contents the merge offsets (value_map keys) or hashes (texts).
    ('value_map', {'1': 'value'}), ('value_map', {True: 'value'}), ('texts', [{'nested': 1}]),
    ('texts', [['list']])])
def test_invalid_mutated_frame_keeps_previous_data_and_runs_next_transform(field, value):
    original = frame()
    def broken(rows):
        rows[0]['texts'].append('poisoned')
        rows[0][field] = value
        return rows
    seen = []
    def later(rows):
        seen.append(copy.deepcopy(rows))
        rows[0]['texts'].append('Later')
        return rows
    ns = pipeline(broken, later)
    result = ns['_vnf_apply_screen_transforms'](original)
    assert seen == [frame()]
    assert original == frame()
    assert merge(result)['texts'] == ['Hello', 'Later']


@pytest.mark.parametrize('outcome', ['raise', 'invalid'])
def test_mutating_callback_failure_keeps_public_containers_and_engine_identity(outcome):
    original = frame()
    engine_object = {'native choice value': []}
    original[0].update(_root=engine_object, value_map={1: engine_object})
    def broken(rows):
        rows[0]['texts'].clear()
        rows[0]['value_map'].clear()
        if outcome == 'raise':
            raise ValueError('owned transform')
        return None
    ns = pipeline(broken)
    result = ns['_vnf_apply_screen_transforms'](original)
    assert result[0]['texts'] == ['Hello']
    assert result[0]['_root'] is engine_object and result[0]['value_map'][1] is engine_object


def test_successful_transform_keeps_native_choice_value_identity():
    original = frame()
    value = {'native value': []}
    original[0].update(value_map={1: value}, choices=['Choose'], _root=value)
    ns = pipeline(lambda rows: rows)
    result = ns['_vnf_apply_screen_transforms'](original)
    assert result[0]['value_map'][1] is value and result[0]['_root'] is value
    assert merge(result)['value_map'][1] is value


@pytest.mark.parametrize('modern', [False, True])
def test_transform_preserves_exact_native_exception(modern):
    signal_type = type('EngineExit', (BaseException if modern else Exception,), {})
    signal = signal_type('owned transfer')
    def transform(rows):
        raise signal
    ns = pipeline(transform, controls=() if modern else (signal_type,))
    with pytest.raises(signal_type) as caught:
        ns['_vnf_apply_screen_transforms'](frame())
    assert caught.value is signal


def test_untagged_interactive_source_does_not_discard_a_valid_transform():
    original = frame() + [dict(_other_interactive=True)]
    ns = pipeline(lambda rows: [dict(_tag="say", texts=["Rebuilt"])])
    result = ns["_vnf_apply_screen_transforms"](original)
    assert len(result) == 1 and result[0]["texts"] == ["Rebuilt"]
    assert not result[0].get("_other_interactive")
