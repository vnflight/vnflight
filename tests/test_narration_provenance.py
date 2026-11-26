"""Story wording is not evidence that an event belongs to a menu caption."""
import copy

import pytest
from hypothesis import given, settings, strategies as st

from vnflight.format import build_wait_data, format_wait_text, presented_controls


PROMPTS = ('What do you do?', 'What do I do?', 'How do you respond?',
           'Which door do you choose?', 'The barista waits for your order.')


def menu(caption=None):
    pending = dict(type='choice_request', id='owned', choices=['Go', 'Stay'])
    if caption is not None:
        pending['full_items'] = [dict(label=caption, is_caption=True),
                                 dict(label='Go'), dict(label='Stay')]
    return pending


@pytest.mark.parametrize('line', PROMPTS)
@pytest.mark.parametrize('kind', ['narration', 'dialogue'])
@pytest.mark.parametrize('adjacent_event', [False, True])
def test_prompt_like_story_survives_menu_adjacency(line, kind, adjacent_event):
    event = dict(type=kind, text=line, _source_id='owned', _source_seq=7)
    if kind == 'dialogue':
        event['character'] = 'Alex'
    pending = menu()
    events = [event] + ([pending] if adjacent_event else [])
    before = copy.deepcopy((events, pending))
    data = build_wait_data(events, pending)
    assert len(data['story']) == 1
    assert data['story'][0]['text'] == line
    assert data['story'][0]['_occurrence_id'] == 'source:owned:7'
    rendered = format_wait_text(data)
    assert line in rendered['text']
    assert [(r['number'], r['label']) for r in presented_controls(data, rendered)] == [(1, 'Go'), (2, 'Stay')]
    assert (events, pending) == before


@pytest.mark.parametrize('caption_marked', [False, True])
@pytest.mark.parametrize('fmt', ['text', 'json'])
def test_only_explicit_caption_projection_is_deduplicated(caption_marked, fmt):
    line = 'What do you do?'
    # The shim has already converted markup at intake. Wire captions are
    # display text; re-parsing them here would corrupt literal braces.
    pending = menu(line)
    event = dict(type='narration', text=line, menu_caption=caption_marked)
    data = build_wait_data([event, pending], pending)
    assert [r['text'] for r in data['story']] == [line]
    assert data['pending']['choices'][0]['caption']
    rendered = format_wait_text(data, fmt=fmt)
    if fmt == 'text':
        # Keep the story occurrence; omit only its redundant unnumbered caption.
        assert line not in rendered['pending']
        assert '1: Go' in rendered['pending'] and '2: Stay' in rendered['pending']
        assert rendered['text'] == line
    else:
        # Structured consumers retain explicit caption provenance and story.
        assert rendered['story'][0]['text'] == line
        assert rendered['pending']['choices'][0]['caption']
        assert [(r['index'], r['label']) for r in rendered['pending']['choices'][1:]] == [(1, 'Go'), (2, 'Stay')]


def test_caption_without_story_and_distinct_caption_both_remain_visible():
    pending = menu('Which route?')
    assert 'Which route?' in format_wait_text(build_wait_data([], pending))['pending']
    data = build_wait_data([dict(type='narration', text='What do you do?')], pending)
    rendered = format_wait_text(data)
    assert rendered['text'] == 'What do you do?'
    assert 'Which route?' in rendered['pending']


@settings(max_examples=60, deadline=None)
@given(st.lists(st.sampled_from(PROMPTS), min_size=1, max_size=8), st.booleans())
def test_distinct_story_occurrences_survive_even_when_the_caption_matches(lines, caption):
    events = [dict(type='narration', text=line, _source_id='owned', _source_seq=i)
              for i, line in enumerate(lines)]
    pending = menu(lines[-1] if caption else None)
    data = build_wait_data(events + [pending], pending)
    assert [r['text'] for r in data['story']] == lines
    assert [r['_occurrence_id'] for r in data['story']] == [f'source:owned:{i}' for i in range(len(lines))]
