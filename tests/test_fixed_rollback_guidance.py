"""Fixed rollback offers the recorded continuation, not a fresh answer."""
from format_helpers import patch_text_interface
import copy

import pytest

from test_preference_ledger import preference_session
from vnflight.format import build_state_data, format_state_text, format_wait_text
from vnflight.handlers import render_tool_result_text
from vnflight.lifecycle import held_for_advance
from vnflight import format as vnflight_format


def fixed_status(*, held=True, fixed=True):
    ns, prefs, persistent = preference_session()
    ns['_vnf_runtime'].rewind_hold = object() if held else None
    ns['renpy'].exports.in_fixed_rollback = lambda: fixed
    before = copy.deepcopy((vars(prefs), vars(persistent)))
    status = ns['_vnf_playback_status']()
    assert (vars(prefs), vars(persistent)) == before
    return status


@pytest.mark.parametrize('held,fixed,reason', [
    (True, True, 'fixed_rollback'), (True, False, 'held_for_advance'),
    (False, True, None), (False, False, None)])
def test_fixed_rollback_guidance_requires_a_restoration_hold(held, fixed, reason):
    assert fixed_status(held=held, fixed=fixed)['pause_reason'] == reason


@pytest.mark.parametrize('kind', ['line', 'input', 'choice'])
@pytest.mark.parametrize('fmt', ['text', 'quiet', 'json'])
def test_state_and_wait_name_the_recorded_continuation_for_fixed_answers(kind, fmt, monkeypatch):
    patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
    status = fixed_status()
    raw = dict(status='running', context={'context': 'in_game'},
               game_state={'playback_status': status})
    if kind != 'line':
        raw['pending_request'] = dict(type=kind + '_request', id='historical',
            choices=['Recorded answer'], prompt='Previous input')
    data = build_state_data(raw)
    for result in (format_state_text(data, fmt=fmt),
                   format_wait_text(dict(playback_status=status, pending=data.get('pending')), fmt=fmt)):
        assert result['playback_status']['pause_reason'] == 'fixed_rollback'
        # A menu's recorded answer is re-picked with act(), which runs the
        # game's setup for that choice; replay() would skip it.
        named = 'act()' if kind == 'choice' else 'replay()'
        assert named in result['pacing_guidance']
        assert 'recorded' in result['pacing_guidance']
        shown = render_tool_result_text(result)
        assert named in shown
        if kind == 'choice':
            assert 'replay()' not in shown
        assert 'Use advance()' not in shown and 'Use input_text()' not in shown
    if kind == 'line':
        assert held_for_advance(raw), 'An ordinary wait must hand back this held interaction.'


def test_leaving_the_fixed_region_restores_ordinary_advance_guidance(monkeypatch):
    patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
    ns, _, _ = preference_session()
    ns['_vnf_runtime'].rewind_hold = object()
    fixed = [True]
    ns['renpy'].exports.in_fixed_rollback = lambda: fixed[0]
    assert ns['_vnf_playback_status']()['pause_reason'] == 'fixed_rollback'
    fixed[0] = False
    result = format_wait_text({'playback_status': ns['_vnf_playback_status']()})
    assert 'use advance()' in result['pacing_guidance'] and 'replay()' not in result['pacing_guidance']
