"""Synthetic terminal rows; preserve content proof across composed reads."""
from types import SimpleNamespace as NS

import pytest

from vnflight.visual_history import VisualHistory, interleaved_visual_items
from vnflight.overlay_presentation import (OverlayPresentationState,
    _book_durable_passive_overlay_delta, _story_render_sections,
    _book_drained_overlay_events)
from vnflight.format import build_wait_data
from vnflight.presentation import story_section
from test_visual_capture_policy import view_frame, eligible
from test_visual_delivery_restart import reader, deliver
from test_visual_history import PNG


def screen(history, rows=('Owned A',), seqs=(10,), anchor='a'*32, **changes):
    event = dict(type='screen_content', _seq=max(seqs), _source_id='owned-source',
        _source_seq=max(seqs), texts=list(rows), overlay_texts=list(rows), overlay_screens=['owned'],
        overlay_texts_by_screen={'owned': list(rows)}, overlay_retained_screens=['owned'],
        overlay_generations={'owned': 'generation'}, passive_overlay_snapshot=True,
        passive_overlay_delta=list(rows), passive_overlay_row_seqs=list(seqs),
        passive_overlay_row_seqs_by_screen={'owned': list(seqs)},
        visual_view=dict(kind='terminal', anchor=anchor, content_only=True))
    event.update(changes)
    history.observe_screen(event)
    return event


def output(event):
    ctx = NS(overlay=OverlayPresentationState())
    records = _book_durable_passive_overlay_delta(ctx, event, authoritative_drain=True)
    # Final screen_text path; no raw events survive in this composed result.
    result = dict(screen_text='\n'.join(r['text'] for r in records),
                  _overlay_deliveries=[dict(r, channel='screen_text') for r in records])
    result['_story_render_sections'] = _story_render_sections(result)
    return result


def test_capture_survives_later_snapshot_and_is_inserted_after_its_text(tmp_path):
    history = VisualHistory()
    first = screen(history)
    history.append(view_frame(1, 'terminal', anchor='a'*32))
    second = screen(history, ('Owned B',), (20,), anchor='b'*32)
    a, b = output(first), output(second)
    result = dict(text='Owned A\nOwned B', _visual_view=dict(anchor='b'*32),
        _story_render_sections=a['_story_render_sections'] + b['_story_render_sections'])
    feed, ctx = reader(tmp_path, history)
    delivered = deliver(feed, ctx, result)
    assert interleaved_visual_items(result['text'], delivered, delivered['_visual_observations']) == [
        ('text', 'Owned A'), ('image', PNG), ('text', '\nOwned B')]
    restarted, ctx2 = reader(tmp_path, history)
    assert '_visual_observations' not in deliver(restarted, ctx2, result)


def test_entire_captured_text_prefix_required_across_replies_and_restart(tmp_path):
    history = VisualHistory()
    first = screen(history)
    both = screen(history, ('Owned A', 'Owned B'), (10, 20))
    history.append(view_frame(1, 'terminal', anchor='a'*32))
    feed, ctx = reader(tmp_path, history)
    assert '_visual_observations' not in deliver(feed, ctx, output(first))
    # Raw/private screen metadata or an unrelated later view isn't delivery.
    assert '_visual_observations' not in deliver(feed, ctx, {'state': both})
    restarted, ctx2 = reader(tmp_path, history)
    result = deliver(restarted, ctx2, output(screen(history, ('Owned B',), (20,), anchor='b'*32)))
    assert len(result['_visual_observations']['visual_frames']) == 1


def test_delta_text_requires_full_captured_panel_and_later_control_snapshot_can_deliver_it(tmp_path):
    history = VisualHistory()
    screen(history, ('Owned A', 'Owned B'), (10, 20), texts=['Owned B'])
    history.append(view_frame(1, 'terminal', anchor='a'*32))
    assert len(history.snapshot()['visual_frames'][0]['content_requirements']) == 2
    feed, ctx = reader(tmp_path, history)
    assert '_visual_observations' not in deliver(feed, ctx, output(screen(
        history, ('Owned B',), (20,), anchor='b'*32)))
    # First row is finally delivered from a snapshot with a live control.
    later = screen(history, anchor='c'*32,
        visual_view=dict(kind='terminal', anchor='c'*32, content_only=False))
    result = deliver(feed, ctx, output(later))
    assert len(result['_visual_observations']['visual_frames']) == 1


@pytest.mark.parametrize('change', [dict(overlay_active=True),
    dict(visual_view=dict(kind='terminal', anchor='a'*32, content_only=False)),
    dict(texts=['Owned unrelated text']), dict(passive_overlay_row_seqs=[])])
def test_incomplete_or_control_bearing_views_keep_exact_anchor_requirement(change):
    history = VisualHistory()
    event = screen(history, **change)
    history.append(view_frame(1, 'terminal', anchor='a'*32))
    assert 'content_requirements' not in history.snapshot()['visual_frames'][0]
    assert not history.snapshot(automatic=True, eligibility=eligible('view:'+'b'*32))['visual_frames']


def test_changed_bridge_and_same_text_do_not_reuse_old_coverage(tmp_path):
    old = VisualHistory()
    feed, ctx = reader(tmp_path, old)
    deliver(feed, ctx, output(screen(old)))
    new = VisualHistory()
    screen(new)
    new.append(view_frame(1, 'terminal', anchor='a'*32))
    ctx.client.visual_history = lambda timeout, **kw: new.snapshot(**kw)
    assert not deliver(feed, ctx).get('_visual_observations', {}).get('visual_frames')
    result = deliver(feed, ctx, output(screen(new)))
    assert len(result['_visual_observations']['visual_frames']) == 1


def test_durable_overlay_rewrite_keeps_tokens_in_story_sections():
    history = VisualHistory()
    event = screen(history)
    ctx = NS(overlay=OverlayPresentationState())
    result = NS(events=[event, dict(type='narration', text='Owned later story', _seq=30)])
    _book_drained_overlay_events(ctx, result)
    sections = [story_section(row) for row in build_wait_data(result.events)['story']]
    assert sections[0]['_visual_content_tokens']
    assert sections[0]['text'] == 'Owned A'


def test_bridge_retains_content_proof_through_snapshot_storage():
    from vnflight.bridge import GameState
    gs = GameState()
    gs.current_game_state = {'see_visuals': True}
    event = screen(VisualHistory())
    for key in list(event):
        if key.startswith('_') or key.startswith('passive_overlay_'):
            event.pop(key)
    gs.push_event(event)
    gs.push_event(view_frame(1, 'terminal', anchor='a'*32))
    stored = next(row for row in gs.get_state()['transcript'] if row['type'] == 'screen_content')
    sections = output(stored)['_story_render_sections']
    tokens = [token for section in sections for token in section['_visual_content_tokens']]
    assert len(gs.get_visual_history(automatic=True, eligibility=eligible(*tokens))['visual_frames']) == 1


def test_contributor_order_not_dictionary_order_defines_row_provenance():
    history = VisualHistory()
    from vnflight.visual_history import visual_content_token
    screen(history, ('Owned A', 'Owned B'), (10, 20),
           overlay_screens=['first', 'second'],
           overlay_texts_by_screen={'second': ['Owned B'], 'first': ['Owned A']})
    history.append(view_frame(1, 'terminal', anchor='a'*32))
    required = [visual_content_token(history.epoch, 10, 'Owned A'),
                visual_content_token(history.epoch, 20, 'Owned B')]
    assert history.snapshot()['visual_frames'][0]['content_requirements'] == required
