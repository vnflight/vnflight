import base64

import pytest

from vnflight.visual_history import VisualHistory, VisualDelivery
from vnflight.visual_settings import byte_limit
from test_visual_history import frame, PNG


def test_all_mode_retains_more_than_64_and_delivers_more_than_eight_in_order():
    history = VisualHistory()
    for n in range(1, 81):
        history.append(frame(n))
    assert all(isinstance(f['image'], bytes) for f, _ in history._frames)
    page = history.snapshot(automatic=True)
    assert [f['capture_sequence'] for f in page['visual_frames']] == list(range(1, 81))
    assert all(f['image'] == PNG for f in page['visual_frames'])
    assert page['omitted_frames'] == 0
    assert history.snapshot(after=page['next_cursor'], automatic=True)['visual_frames'] == []


@pytest.mark.parametrize('value,size', [('512 MiB', 512*1024**2), ('1.5 GiB', 1536*1024**2), ('2GB', 2_000_000_000)])
def test_operator_byte_units_do_not_allocate_the_budget(monkeypatch, value, size):
    monkeypatch.setenv('VNFLIGHT_VISUAL_BUFFER_BYTES', value)
    history = VisualHistory()
    assert history.max_bytes == size
    assert history._bytes == 0


@pytest.mark.parametrize('value', ['0', '-1GB', 'many', '65GiB'])
def test_invalid_operator_budget_is_explicit(monkeypatch, value):
    monkeypatch.setenv('TEST_SIZE', value)
    with pytest.raises(ValueError):
        byte_limit('TEST_SIZE', 123)


def test_sampling_is_operator_configurable(monkeypatch):
    monkeypatch.setenv('VNFLIGHT_VISUAL_REPLY_IMAGES', '3')
    history = VisualHistory()
    for n in range(1, 12):
        history.append(frame(n))
    assert [f['seq'] for f in history.snapshot(automatic=True)['visual_frames']] == [1, 6, 11]


def test_reply_byte_cap_reports_omissions_and_retention_counts_compressed_bytes():
    history = VisualHistory(max_bytes=12000, max_response_bytes=4500)
    raw = b'x' * 3000
    for n in range(1, 4):
        history.append(frame(n, base64.b64encode(raw).decode('ascii')))
    assert history._bytes <= 12000
    assert history._frames[-1][0]['image'] == raw
    page = history.snapshot(automatic=True)
    assert len(page['visual_frames']) == 1
    assert page['omitted_frames'] > 0
    # Oldest first; the byte cap defers the rest instead of consuming them.
    assert page['visual_frames'][0]['seq'] == history._frames[0][0]['seq']
    assert page['has_more']


def test_invalid_frames_cannot_grow_metadata_without_bound():
    history = VisualHistory(max_bytes=10000)
    for n in range(1, 1001):
        history.append(frame(n, 'not-base64'))
    assert 0 < history._bytes <= 10000
    assert len(history._frames) < 1000
    assert history.snapshot()['gap']['reason'] == 'retention'


def test_more_than_128_delivered_frames_stay_consumed_behind_held_frame():
    history = VisualHistory()
    history.append(frame(1, after_story_id='not-read'))
    for n in range(2, 202):
        history.append(frame(n))
    page = history.snapshot(automatic=True, eligibility=dict(anchors=[], consumed=[]))
    assert len(page['visual_frames']) == 200
    again = history.snapshot(after=page['next_cursor'], automatic=True,
                             eligibility=dict(anchors=['not-read'], consumed=page['consumed_sequences']))
    assert [f['seq'] for f in again['visual_frames']] == [1]
