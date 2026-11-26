"""Delayed story handling and automatic image delivery share occurrence identity."""
import pytest

from vnflight.format import build_wait_data, format_wait_text
from vnflight.presentation import story_section
from vnflight.visual_history import VisualHistory, interleaved_visual_items
from test_visual_delivery_restart import reader
from test_visual_history import frame, PNG


@pytest.mark.parametrize('late_kind', ['connection', 'restart'])
def test_hidden_late_story_does_not_publish_its_image_as_current(tmp_path, late_kind):
    history = VisualHistory()
    feed, ctx = reader(tmp_path, history)
    feed.start_new(ctx.client)
    history.append(frame(1, after_story_id='old-line'))
    boundary = feed.begin(ctx.client, {})
    history.append(frame(2, after_story_id='current-line'))
    data = build_wait_data([
        dict(type='narration', text='Earlier observation.', story_id='old-line',
             _source_id='old-shim', _source_seq=1, _seq=2, late_delivery=late_kind),
        dict(type='narration', text='Current observation.', story_id='current-line',
             _source_id='current-shim', _source_seq=2, _seq=3),
    ])
    text = 'Selected.\n' + format_wait_text(data)['delivery_note'] + '\nCurrent observation.'
    result = dict(text=text, _story_render_sections=[story_section(r) for r in data['story']])
    out = feed.attach(ctx, result, feed.scope(ctx.client), {}, boundary=boundary)
    page = out['_visual_observations']
    assert [f['seq'] for f in page['visual_frames']] == [2]
    assert interleaved_visual_items(text, out, page) == [('text', text), ('image', PNG)]
    assert 'old-line' not in feed.story_ids
    # An unmatched old image does not make a restarted reader resend the new one.
    restarted, fresh_ctx = reader(tmp_path, history)
    again = restarted.attach(fresh_ctx, {'text': 'Current controls.'},
                             restarted.scope(fresh_ctx.client), {})
    assert not again.get('_visual_observations', {}).get('visual_frames')
