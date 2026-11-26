"""A selected panel and the dialogue beneath it share one captured frame."""
from types import SimpleNamespace as NS

import pytest

from vnflight.format import build_wait_data
from vnflight.presentation import story_section
from vnflight.visual_history import VisualHistory, interleaved_visual_items
from test_advance_attribution import dialogue, SDK
from test_shim_static import _screenshot_namespace, _screenshot_player, _FakeClock, _RecordingClient
from test_visual_capture_policy import view_frame, eligible
from test_visual_delivery_restart import reader, deliver
from test_visual_history import PNG
from test_visual_terminal_delivery import screen, output


def narration():
    row = build_wait_data([dict(type='narration', text='Owned dialogue beneath the panel.',
        story_id='visible-dialogue', _seq=40, _source_seq=40, _source_id='owned')])['story'][0]
    return story_section(row)


@pytest.mark.parametrize('version', SDK)
def test_drawn_say_keeps_its_published_visual_identity(version):
    p, _, _, say, _, story = dialogue(version)
    observed = []
    say('Owned dialogue beneath the panel.',
        lambda: observed.append(p.runtime.say_owner.get('visual_story')))
    assert observed == [(p.runtime.timeline_serial,
                         story('Owned dialogue beneath the panel.')['story_id'])]


@pytest.mark.parametrize('has_drawn_story', [False, True])
def test_selected_capture_uses_drawn_anchor_not_capture_time_owner(has_drawn_story):
    player, clock, client = _screenshot_player(), _FakeClock(), _RecordingClient()
    player.see_visuals = True
    ns, _ = _screenshot_namespace(clock, client, player, lambda: b'pixels')
    ns.update(_VNF_NATIVE_DICT_TYPE=dict,
        _vnf_runtime=NS(timeline_serial=2, last_story=(2, {'story_id': 'unrelated'})),
        _vnf_presented_say=lambda: dict(serial=4, visual_story=(2, 'undrawn-later-line')))
    view = dict(anchor='a'*32, occurrence='b'*32, kind='terminal', stage='sample')
    if has_drawn_story:
        view['after_story_id'] = 'visible-dialogue'
    ns['_vnf_capture_screenshot'](triggers=['selected_view'], view=view)
    visual = client.pushes[-1]['visual']
    assert visual['view_anchor'] == 'a'*32
    assert visual.get('after_story_id') == ('visible-dialogue' if has_drawn_story else None)
    assert 'before_story' not in visual


@pytest.mark.parametrize('exact_view', [False, True])
def test_terminal_image_waits_for_dialogue_then_survives_reader_restart(tmp_path, exact_view):
    history = VisualHistory()
    panel = output(screen(history))
    capture = view_frame(1, 'terminal', anchor='a'*32)
    capture['visual']['after_story_id'] = 'visible-dialogue'
    history.append(capture)
    if exact_view:
        panel['_visual_view'] = dict(anchor='a'*32)
    feed, ctx = reader(tmp_path, history)
    assert '_visual_observations' not in deliver(feed, ctx, panel)
    restarted, ctx = reader(tmp_path, history)
    section = narration()
    result = dict(text=section['text'] + '\nOwned later line.', _story_render_sections=[section])
    delivered = deliver(restarted, ctx, result)
    page = delivered['_visual_observations']
    assert interleaved_visual_items(result['text'], delivered, page) == [
        ('text', section['text']), ('image', PNG), ('text', '\nOwned later line.')]
    assert '_visual_observations' not in deliver(restarted, ctx, result)


@pytest.mark.parametrize('dialogue_first', [False, True])
def test_same_reply_image_follows_both_panel_and_dialogue(dialogue_first):
    history = VisualHistory()
    panel = output(screen(history))['_story_render_sections']
    capture = view_frame(1, 'terminal', anchor='a'*32)
    capture['visual']['after_story_id'] = 'visible-dialogue'
    history.append(capture)
    sections = [narration()] + panel if dialogue_first else panel + [narration()]
    text = '\n'.join(s['text'] for s in sections)
    page = history.snapshot(automatic=True, eligibility=eligible('visible-dialogue', 'view:'+'a'*32))
    assert interleaved_visual_items(text + '\nLater.', dict(_story_render_sections=sections), page) == [
        ('text', text), ('image', PNG), ('text', '\nLater.')]
