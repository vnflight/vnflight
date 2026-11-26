"""Real HTTP coverage beyond the route limit; owned synthetic frames only."""
from types import SimpleNamespace as NS

import pytest

from test_bridge_http import provisioned_bridge, _assign_slot
from test_visual_history import frame, PNG
from vnflight.visual_history import VisualDelivery


def test_full_eligibility_ledger_uses_body_and_keeps_story_unread(provisioned_bridge):
    bridge = provisioned_bridge
    slot = _assign_slot(bridge)
    gs, client = bridge.manager.get(slot), bridge.clients[slot]
    # The largest supported coverage ledger, not merely the live 4-KiB cutoff.
    anchors = ['%0159d' % n + 'x' for n in range(512)]
    anchors[-1] = 'f' * 32  # Frame story ids have their own, shorter limit.
    gs.push_event(frame(1, after_story_id=anchors[-1]))
    gs.push_event(dict(type='narration', text='Owned unread story.'))
    before = gs.get_state()['transcript']
    result = client.visual_history(automatic=True,
        eligibility=dict(anchors=anchors, consumed=[], current_view=''))
    assert [f['image'] for f in result['visual_frames']] == [PNG]
    assert gs.get_state()['transcript'] == before


def test_long_reader_session_does_not_silently_stop_images(provisioned_bridge):
    bridge = provisioned_bridge
    slot = _assign_slot(bridge)
    gs, client = bridge.manager.get(slot), bridge.clients[slot]
    client.see_visuals = True
    feed = VisualDelivery()
    ctx = NS(client=client, hooks=NS(format_screenshot=None))
    for n in range(1, 281):
        anchor = '%032x' % n
        gs.push_event(frame(n, after_story_id=anchor))
        result = dict(text='Owned line.', _story_render_sections=[dict(
            channel='text', text='Owned line.', _story_parts=[dict(_story_id=anchor)])])
        delivered = feed.attach(ctx, result, feed.scope(client), {})
        assert [f['capture_sequence'] for f in delivered['_visual_observations']['visual_frames']] == [n]


@pytest.mark.parametrize('body', [dict(automatic='true'), dict(images='yes'),
    dict(limit=9), dict(extra=True), dict(eligibility=dict(anchors=['x']*8193, consumed=[])),
    dict(eligibility=dict(anchors=['x'*100000], consumed=[]))])
def test_body_validation_is_bounded(provisioned_bridge, body):
    slot = _assign_slot(provisioned_bridge)
    code, result, _ = provisioned_bridge.post('/%s/visual-history' % slot, body)
    assert code == 400 and result['error_reason'] == 'invalid_payload'


def test_visual_body_read_requires_the_bound_slot_credential(provisioned_bridge):
    bridge = provisioned_bridge
    first, second = _assign_slot(bridge), _assign_slot(bridge)
    route = '/%s/visual-history' % first
    assert bridge.post(route, {}, token=None)[0] == 403
    assert bridge.post(route, {}, token=bridge.clients[second].token)[0] == 403
    assert bridge.post(route, {}, token=bridge.clients[first].fixture_shim_token, role='shim')[0] == 403
    assert bridge.post(route, {})[0] == 200


def test_status_only_http_probe_reports_readiness_without_images_or_consumption(provisioned_bridge):
    bridge = provisioned_bridge
    slot = _assign_slot(bridge)
    gs, client = bridge.manager.get(slot), bridge.clients[slot]
    view = 'a' * 32
    boundary = client.visual_history(status_only=True, images=False)['latest_cursor']
    gs.push_event(frame(1, view_anchor=view))
    status = client.visual_history(after=boundary, status_only=True, images=False, view=view)
    assert status['visual_frames'] == [] and status['view_ready'] is True
    assert status['latest_cursor'] != boundary
    assert client.visual_history(after=boundary)['visual_frames'][0]['image'] == PNG
