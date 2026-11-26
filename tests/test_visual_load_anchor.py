"""A loaded scene must not depend on narration abandoned by the load."""
import base64

import pytest

from test_dialogue_timeline_dedup import dialogue_runtime
from test_shim_static import _screenshot_namespace, _screenshot_player, _FakeClock
from test_visual_history import PNG, frame
from vnflight.visual_history import VisualHistory


@pytest.mark.parametrize('engine', [(6, 99, 12), (7, 5, 2), (8, 5, 2)])
def test_loaded_scene_does_not_wait_for_abandoned_story(engine):
    runtime = dialogue_runtime(engine_version=engine)
    client = runtime.ns['_vnf_client']
    client._visual_last_story_id = 'abandoned-before-load'
    runtime.transition('load')
    player = _screenshot_player()
    player.see_visuals = True
    shot, _ = _screenshot_namespace(_FakeClock(), client, player,
                                   lambda: base64.b64decode(PNG))
    shot.update(_vnf_runtime=runtime.ns['_vnf_runtime'], _VNF_NATIVE_DICT_TYPE=dict,
                _vnf_presented_say=lambda: None)
    shot['_vnf_capture_screenshot'](triggers=['scene_change'])
    capture = dict(runtime.events[-1], _source_id='owned')
    capture['visual']['sequence'] = 1
    history = VisualHistory()
    history.append(capture)
    page = history.snapshot(automatic=True, eligibility=dict(anchors=[], consumed=[]))
    assert [f['capture_sequence'] for f in page['visual_frames']] == [1]
    assert capture['visual'].get('before_story') is True

    # New narration still needs delivery; a load is not a blanket exemption.
    history.append(frame(2, after_story_id='new-unread-line'))
    assert history.snapshot(after=page['next_cursor'], automatic=True,
                            eligibility=dict(anchors=[], consumed=[]))['visual_frames'] == []


def test_start_boundary_keeps_ending_anchor_until_its_text_is_delivered():
    runtime = dialogue_runtime()
    client = runtime.ns['_vnf_client']
    client._visual_last_story_id = 'last-ending-line'
    runtime.transition('start')
    assert client._visual_last_story_id == 'last-ending-line'
