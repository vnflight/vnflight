"""Every reader sees a rollback boundary without discarding historical lines."""
import pytest

from vnflight.format import build_wait_data, format_event, format_wait_text
from vnflight.handlers import _rendered_transcript_entries


@pytest.mark.parametrize('reason,phrase', [('load', 'Game loaded'), ('rollback', 'Game rolled back')])
def test_wait_and_transcript_share_visible_timeline_marker(reason, phrase):
    events = [
        dict(type='dialogue', character='Ana', text='Original branch', _seq=1),
        dict(type='dialogue', character='Ana', text='Abandoned branch', _seq=2),
        dict(type='game_resumed', reason=reason, _seq=3),
        dict(type='dialogue', character='Ana', text='Restored branch', _seq=4),
    ]
    data = build_wait_data(events)
    rows = data['story']
    assert len(rows) == 4 and rows[2]['source'] == 'timeline_boundary'
    assert phrase in rows[2]['text']
    assert rows[2]['_bridge_seq'] == 3
    transcript = [text for _, _, text in _rendered_transcript_entries(events)]
    assert len(transcript) == 4 and transcript[2] == rows[2]['text']
    assert 'Abandoned branch' in transcript[1] and 'Restored branch' in transcript[3]
    wait = format_wait_text(data, fmt='text')['text']
    assert wait.count(rows[2]['text']) == 1
    assert wait.index('Abandoned branch') < wait.index(phrase) < wait.index('Restored branch')
    assert format_event(events[2], quiet=True, verbose=False, colour=False) == rows[2]['text']


def test_distinct_rollbacks_are_not_folded_as_a_repeated_line():
    data = build_wait_data([dict(type='game_resumed', reason='rollback', _seq=seq) for seq in (5, 9)])
    assert len(data['story']) == 2
    assert data['story'][0]['_occurrence_id'] != data['story'][1]['_occurrence_id']


def test_unclassified_restart_is_not_announced_as_a_new_game_or_rollback():
    # Ren'Py start callbacks also run when returning to the title screen.
    assert not build_wait_data([dict(type='game_started', _seq=1)])['story']
