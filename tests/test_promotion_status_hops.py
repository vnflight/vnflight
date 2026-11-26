"""A consumed status survives every promotion, and endings are not doubled.

The second promotion of one act result once erased the stat/inventory
status the first had kept, and absorbing a rejected wait appended an ending
row a second time when its render differed.
"""
import pytest

from vnflight import handlers


def test_a_consumed_status_survives_two_promotions():
    result = {'text': 'older', 'status': '[inventory updated] bread',
              '_data': {'status': {'inventory': ['bread']}}}
    handlers._merge_newer_render(result, {'text': 'w1', 'status': 'advancing', '_data': {'status': 'advancing'}}, keep_story=False)
    handlers._merge_newer_render(result, {'text': 'w2', 'status': 'Waiting for choice', '_data': {}}, keep_story=False)
    assert 'bread' in result['status'] and 'Waiting for choice' in result['status']
    assert result['status'].count('bread') == 1


def test_absorbing_a_wait_does_not_repeat_an_ending_by_sequence():
    result = {'text': 'kept', 'endings': [{'seq': 5, 'name': 'good'}]}
    handlers._merge_newer_render(result, {'endings': [{'seq': 5, 'name': 'good', 'text': 'The End'}],
                                                    'lifecycle': [{'seq': 6, 'kind': 'game_ended'}]}, keep_story=True, adopt_state=False)
    assert len(result['endings']) == 1 and result['lifecycle'] == [{'seq': 6, 'kind': 'game_ended'}]


def test_a_recovered_observation_keeps_a_status_consumed_two_promotions_ago():
    # The non-current render once read the marker the promotion had replaced.
    result = {'text': 'older', 'status': '[inventory updated] bread',
              '_data': {'status': {'inventory': ['bread']}}}
    handlers._merge_newer_render(result, {'text': 'w1', 'status': 'advancing', '_data': {}}, keep_story=False)
    handlers._merge_newer_render(result, {'text': 'w2', 'status': 'Waiting for choice', '_data': {}}, keep_story=False)
    result['surface_current'] = False
    text = handlers.render_tool_result_text(result)
    assert 'bread' in text and 'Waiting for choice' not in text


def _consumed():
    return {'text': 'A gift arrived.', 'status': '[inventory updated] bread',
            '_data': {'status': {'inventory': ['bread']}}}


def _carried_by(path):
    if path == 'story_preserving':
        result = _consumed()
        handlers._merge_newer_render(result, {'text': 'Next line.', '_data': {}}, keep_story=True)
    else:
        result = {'text': 'Current screen.', '_data': {}}
        handlers._merge_newer_render(result, _consumed(), keep_story=True, adopt_state=False)
    return result


@pytest.mark.parametrize('path', ['story_preserving', 'absorb'])
def test_every_carry_path_keeps_a_consumed_status_for_later_hops(path):
    # The preserving and absorbing paths once kept the display string but not its consumed provenance.
    result = _carried_by(path)
    handlers._merge_newer_render(result, {'text': 'Next screen.', 'status': 'Waiting for choice', '_data': {}}, keep_story=False)
    handlers._merge_newer_render(result, {'text': 'Last screen.', 'status': 'Waiting for choice', '_data': {}}, keep_story=False)
    assert result['status'].count('bread') == 1 and 'Waiting for choice' in result['status']
    result['surface_current'] = False
    text = handlers.render_tool_result_text(result)
    assert 'bread' in text and 'Waiting for choice' not in text


def test_two_consumed_updates_are_both_kept_once():
    result = _consumed()
    second = {'text': 'Coins.', 'status': '[stats updated] coins +2', '_data': {'status': {'coins': 2}}}
    handlers._merge_newer_render(result, second, keep_story=False)
    handlers._merge_newer_render(result, {'text': 'Then.', 'status': 'Waiting for choice', '_data': {}}, keep_story=False)
    assert result['status'].count('bread') == 1 and result['status'].count('coins +2') == 1
