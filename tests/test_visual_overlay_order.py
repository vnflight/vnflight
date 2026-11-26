"""Native layer captions anchor their screenshots without authored-text heuristics."""
import base64

import pytest

from test_layer_caption_occurrences import setup
from test_shim_static import _screenshot_namespace, _screenshot_player, _FakeClock
from test_visual_history import PNG
from test_visual_delivery_restart import reader, deliver
from vnflight.format import build_wait_data
from vnflight.presentation import story_section
from vnflight.visual_history import VisualHistory, interleaved_visual_items


def capture(ns):
    player = _screenshot_player()
    player.see_visuals = True
    shot, _ = _screenshot_namespace(_FakeClock(), ns['_vnf_client'], player,
                                    lambda: base64.b64decode(PNG))
    shot.update(_vnf_runtime=ns['_vnf_runtime'], _vnf_presented_say=lambda: None,
                _VNF_NATIVE_DICT_TYPE=dict)
    shot['_vnf_capture_screenshot'](triggers=['scene_change'])


def result(row):
    story = build_wait_data([dict(row, _seq=1, _source_seq=1, _source_id='owned')])['story'][0]
    section = story_section(story)
    return dict(text=section['text'], _story_render_sections=[section])


@pytest.mark.parametrize('literal', [False, True])
def test_overlay_image_waits_for_its_caption_not_previous_dialogue(tmp_path, literal):
    ns, show, texts, events = setup()
    previous = dict(type='narration', text='Owned preceding dialogue.', story_id='preceding')
    edit_state = (ns['_vnf_runtime'].timeline_serial, previous)
    ns['_vnf_runtime'].last_story = edit_state
    ns['_vnf_client']._visual_last_story_id = 'preceding'
    if literal:
        show(what=ns['renpy'].text.text.Text('Owned warning above the scene.'))
    else:
        show('Owned chapter heading.')
    caption = next(row for row in events if row.get('source') == 'text_overlay')
    capture(ns)
    screenshot = events[-1]
    assert screenshot['visual']['after_story_id'] == caption['story_id']
    # Overlay publication must not become a spoken-line extend/{fast} parent.
    assert ns['_vnf_runtime'].last_story is edit_state
    history = VisualHistory()
    screenshot['_source_id'] = 'owned-capture'
    screenshot['visual']['sequence'] = 1
    history.append(screenshot)
    feed, ctx = reader(tmp_path, history)
    assert '_visual_observations' not in deliver(feed, ctx, result(previous))
    output = deliver(feed, ctx, result(caption))
    assert interleaved_visual_items(output['text'], output, output['_visual_observations']) == [
        ('text', caption['text']), ('image', PNG)]


def test_failed_overlay_publication_keeps_the_previous_anchor():
    ns, show, _, events = setup()
    client = ns['_vnf_client']
    client._visual_last_story_id = 'preceding'
    push = client.push_event
    client.push_event = lambda *a, **kw: None
    show('Owned caption.')
    assert client._visual_last_story_id == 'preceding'
    client.push_event = push
    show('Owned caption.')
    assert client._visual_last_story_id == events[-1]['story_id']


def test_reoffered_overlay_keeps_its_new_occurrence_identity():
    ns, show, _, events = setup()
    show('Owned repeated heading.')
    first = events[-1]['story_id']
    ns['_vnf_call_visual']('hide', ns['native_hide'], ('text',), {})
    show('Owned repeated heading.')
    second = events[-1]['story_id']
    assert first != second
    capture(ns)
    assert events[-1]['visual']['after_story_id'] == second
