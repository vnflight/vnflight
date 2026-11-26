"""Rendered fades and streamed text; synthetic owned screens only."""
from types import SimpleNamespace as NS

import pytest

from test_visual_capture_policy import model, observe, draw
from test_postrender_screenshots import environment


def test_terminal_does_not_treat_scraper_intervals_as_completed_text():
    ns, rt, now, captures, visible, _ = model()
    ns['_vnf_register_visual_screen']('owned', kind='terminal', stages=2)
    for i in range(9):
        now[0] = i * .5
        observe(ns, 'Owned growing signal ' + str(i))
        draw(ns)
        now[0] += .2
        draw(ns)  # No new scrape yet; the old 150-ms rule fired here.
    assert len(captures) == 1
    assert captures[0]['view']['stage'] == 'sample'
    now[0] = 4.5
    observe(ns, 'Owned growing signal 8')
    assert not draw(ns)
    now[0] = 5.1
    assert draw(ns)
    assert [c['view']['stage'] for c in captures] == ['sample', 'settled']
    for i in range(20):
        now[0] += 1
        observe(ns, 'Further text ' + str(i))
        assert not draw(ns)


def test_native_typewriter_completion_gets_final_frame_after_early_sample():
    ns, _, now, captures, visible, _ = model()
    ns['_vnf_register_visual_screen']('owned', kind='terminal', stages=2)
    visible['owned'].slow = True
    observe(ns)
    now[0] = 2.1
    observe(ns)
    assert draw(ns)
    now[0] = 5
    assert not draw(ns)
    visible['owned'].slow = False
    assert draw(ns)
    assert captures[-1]['view']['stage'] == 'settled'


def transform(ns, alpha=0):
    node = NS(state=NS(alpha=alpha), slow=False, children=[])
    ns['_vnf_is_displayable'] = lambda n, kind: kind == 'Transform' and hasattr(n, 'state')
    ns['_vnf_displayable_children'] = lambda n: getattr(n, 'children', [])
    return node


def test_selected_panel_waits_for_actual_fade_even_with_ready_hint():
    ns, _, now, captures, visible, _ = model()
    node = visible['owned'] = transform(ns)
    ns['_vnf_register_visual_screen']('owned', readiness=lambda r: True)
    observe(ns)
    assert not draw(ns)
    for i in range(1, 11):
        now[0] = i / 10
        node.state.alpha = i / 10
        assert not draw(ns)
    now[0] = 1.4
    assert draw(ns) and len(captures) == 1


def test_static_map_still_fits_existing_delivery_opportunity():
    ns, _, now, captures, _, _ = model()
    ns['_vnf_register_visual_screen']('owned', kind='map')
    observe(ns)
    assert not draw(ns)
    now[0] = .2
    assert draw(ns) and len(captures) == 1


@pytest.mark.parametrize('kind,stages,expected', [('terminal', 2, 2), ('map', 1, 1)])
def test_looping_selected_transform_has_bounded_samples(kind, stages, expected):
    ns, rt, now, captures, visible, redraws = model()
    node = visible['owned'] = transform(ns)
    ns['_vnf_register_visual_screen']('owned', kind=kind, stages=stages)
    observe(ns)
    for i in range(110):
        now[0] = i / 10
        node.state.alpha = i % 2
        draw(ns)
    count = len(redraws)
    assert len(captures) == expected and rt.visual_candidate['sent'] == stages
    assert all(c['view']['stage'] == 'sample' for c in captures)
    now[0] = 12
    draw(ns)
    assert len(redraws) == count


def test_empty_looping_terminal_still_does_not_emit_a_shell():
    ns, rt, now, captures, visible, _ = model()
    node = visible['owned'] = transform(ns)
    ns['_vnf_register_visual_screen']('owned', kind='terminal', stages=2)
    observe(ns, text='')
    for i in range(110):
        now[0] = i / 10
        node.state.alpha = i % 2
        draw(ns)
    assert not captures and rt.visual_candidate['sent'] == 0


def scene():
    ns, iface, _ = environment()
    now, captures, screens = [0.0], [], {}
    ns['vnf_player'].see_visuals = True
    ns['_vnf_clock'] = lambda: now[0]
    ns['_vnf_client'] = NS(_visual_last_context=(1, 1))
    ns['renpy'].get_screen = screens.get
    # The engine's scene lists, in show order.
    ns['_vnf_visual_live_screens'] = lambda: list(screens.items())
    ns['_vnf_capture_screenshot'] = lambda **kw: captures.append(kw) or True
    ns['_vnf_request_screenshot']('scene_change')
    ns['_vnf_screenshot_after_draw'](iface)
    assert captures == [dict(triggers=['scene_change'])]
    return ns, iface, now, captures, screens


def test_scenery_then_faded_overlay_once_without_text_triggering_more_images():
    ns, iface, now, captures, screens = scene()
    node = screens['owned_room'] = transform(ns)
    for at, alpha in ((.5, 0), (.8, .3), (1.1, .6), (1.5, 1)):
        now[0] = at
        node.state.alpha = alpha
        ns['_vnf_request_screenshot']('interaction')
        ns['_vnf_screenshot_after_draw'](iface)
        assert len([c for c in captures if c.get('triggers')]) == 1
    now[0] = 2.1
    ns['_vnf_screenshot_after_draw'](iface)
    assert captures[-1] == dict(triggers=['presentation_change'])
    for i in range(3):
        now[0] += 1
        node.text = 'Owned later dialogue ' + str(i)
        ns['_vnf_screenshot_after_draw'](iface)
    assert len([c for c in captures if c.get('triggers')]) == 2


def test_transparent_overlay_does_not_spend_followup_before_delayed_fade():
    ns, iface, now, captures, screens = scene()
    node = screens['owned_room'] = transform(ns)
    ns['_vnf_capture_screenshot'] = lambda **kw: None  # Identical scenery pixels.
    now[0] = .5
    ns['_vnf_screenshot_after_draw'](iface)
    now[0] = 1.1
    ns['_vnf_screenshot_after_draw'](iface)
    assert ns['_vnf_runtime'].visual_scene_followup is not None
    node.state.alpha = 1
    now[0] = 2
    ns['_vnf_screenshot_after_draw'](iface)
    ns['_vnf_capture_screenshot'] = lambda **kw: captures.append(kw) or True
    now[0] = 2.6
    ns['_vnf_screenshot_after_draw'](iface)
    assert captures[-1] == dict(triggers=['presentation_change'])
    assert ns['_vnf_runtime'].visual_scene_followup is None


@pytest.mark.parametrize('end', ['unchanged', 'timeline', 'disabled', 'loop'])
def test_followup_is_bounded_and_cannot_survive_a_new_timeline(end):
    ns, iface, now, captures, screens = scene()
    if end != 'unchanged':
        screens['owned_room'] = transform(ns)
    if end == 'timeline':
        ns['_vnf_runtime'].timeline_serial += 1
    if end == 'disabled':
        ns['vnf_player'].screenshot_enabled = False
    for i in range(1, 90):
        now[0] = i / 10
        if end == 'loop':
            screens['owned_room'].state.alpha = i % 2
        ns['_vnf_screenshot_after_draw'](iface)
    expected = [dict(triggers=['scene_change'])]
    if end == 'loop':
        expected.append(dict(triggers=['presentation_change']))
    assert captures == expected
    assert ns['_vnf_runtime'].visual_scene_followup is None


class OwnedTransition:
    pass


class OwnedStillHold(OwnedTransition):
    def __init__(self, new_widget, old_widget=None):
        self.new_widget, self.old_widget = new_widget, old_widget


def room_hold():
    ns, iface, now, captures, screens = scene()
    captures[:] = []
    ns['renpy'].display.transition = NS(Transition=OwnedTransition, NoTransition=OwnedStillHold)
    ns['_vnf_displayable_children'] = lambda node: getattr(node, 'children', [])
    ns['_vnf_slow_text_ids'] = lambda root: [1] if getattr(root, 'slow', False) else []
    still = OwnedStillHold(NS(children=[]), OwnedTransition())
    root = NS(children=[still])
    ns['_vnf_runtime'].key_event_frame = (root, ns['renpy'].game.context(), 1)
    iface.trans_pause = True
    ns['_vnf_request_screenshot']('scene_change')
    return ns, iface, now, captures, screens, still, root


def test_room_hold_captures_drawn_scenery_then_nvl_once_without_text_trigger():
    ns, iface, now, captures, screens, _, root = room_hold()
    ns['_vnf_screenshot_after_draw'](iface)
    assert captures == [dict(triggers=['scene_change'])]
    # The old scene includes a transition, but Pause renders only new_widget.
    iface.trans_pause = False
    now[0] = .4
    screens['nvl'] = NS(children=[], slow=False)
    ns['_vnf_screenshot_after_draw'](iface)
    now[0] = 1
    root.slow = True
    ns['_vnf_screenshot_after_draw'](iface)
    assert len(captures) == 1
    root.slow = False
    now[0] = 1.1
    ns['_vnf_screenshot_after_draw'](iface)
    assert captures == [dict(triggers=['scene_change']), dict(triggers=['presentation_change'])]
    for i in range(20):
        now[0] += .3
        screens['nvl'].text = 'Owned changing text ' + str(i)
        ns['_vnf_screenshot_after_draw'](iface)
    assert len(captures) == 2


@pytest.mark.parametrize('kind', ['fade', 'nested_fade', 'custom_hold', 'stale_frame', 'unknown', 'oversize'])
def test_only_current_unblended_sdk_hold_can_capture_during_transition(kind):
    ns, iface, now, captures, screens, hold, root = room_hold()
    if kind == 'fade':
        root.children = [OwnedTransition()]
    elif kind == 'nested_fade':
        hold.new_widget.children = [OwnedTransition()]
    elif kind == 'custom_hold':
        class CustomHold(OwnedStillHold):
            pass
        root.children = [CustomHold(NS(children=[]))]
    elif kind == 'stale_frame':
        ns['_vnf_runtime'].key_event_frame = (root, object(), 1)
    elif kind == 'unknown':
        ns['renpy'].display.transition = NS()
    elif kind == 'oversize':
        hold.new_widget.children = [NS(children=[]) for _ in range(520)]
    ns['_vnf_screenshot_after_draw'](iface)
    assert not any(c.get('triggers') for c in captures)
    assert ns['_vnf_runtime']._vnf_screenshot_pending.get('scene_change')


def test_disabled_visuals_never_add_hold_to_agent_history():
    ns, iface, now, captures, screens, _, _ = room_hold()
    ns['vnf_player'].see_visuals = False
    ns['_vnf_screenshot_after_draw'](iface)
    assert not any(c.get('triggers') for c in captures)


@pytest.mark.parametrize('scraped', [False, True])
def test_still_hold_does_not_bypass_selected_terminal_readiness(scraped):
    ns, iface, now, captures, screens, _, _ = room_hold()
    ns['_vnf_visual_screens']['owned_terminal'] = ('terminal', 2, None, None, None)
    screens['owned_terminal'] = NS(children=[])
    if scraped:
        ns['_vnf_runtime'].visual_candidate = dict(ready=False)
    ns['_vnf_screenshot_after_draw'](iface)
    assert not any(c.get('triggers') for c in captures)
    assert ns['_vnf_runtime']._vnf_screenshot_pending.get('scene_change')


def test_scenes_only_ignores_registered_terminal_and_keeps_room_pose():
    ns, iface, _, captures, screens, _, _ = room_hold()
    ns['vnf_player'].visual_screens = False
    ns['_vnf_visual_screens']['owned_terminal'] = ('terminal', 2, None, None, None)
    screens['owned_terminal'] = NS(children=[])
    ns['_vnf_runtime'].visual_candidate = dict(ready=False)
    ns['_vnf_screenshot_after_draw'](iface)
    assert captures == [dict(triggers=['scene_change'])]
    assert ns['_vnf_runtime'].visual_scene_followup is None


def test_screens_only_keeps_map_and_excludes_initial_and_scene_frames():
    ns, iface, _, captures, _ = scene()
    ns['vnf_player'].visual_scenes = False
    ns['_vnf_client']._visual_last_context = None
    captures.clear()
    ns['_vnf_request_screenshot']('scene_change')
    ns['_vnf_screenshot_after_draw'](iface)
    assert captures == [{}]  # Ordinary stream refresh.
    ns, _, now, captures, _, _ = model()
    ns['vnf_player'].visual_scenes = False
    ns['_vnf_register_visual_screen']('owned', kind='map')
    observe(ns)
    now[0] = .5
    draw(ns)
    assert [c['triggers'] for c in captures] == [['selected_view']]
