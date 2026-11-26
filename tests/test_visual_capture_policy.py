"""Owned synthetic views: selection, readiness and delivery are separate."""
import uuid
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions
from test_visual_history import frame, PNG
from test_visual_delivery_restart import reader, deliver
from vnflight.visual_history import VisualHistory, interleaved_visual_items
from vnflight.presentation import presentation_from_state, copy_presentation


def model():
    now, captures, redraws = [0.0], [], []
    screen = NS(slow=False)
    visible = {'owned': screen}
    runtime = NS(timeline_serial=1, visual_candidate=None, visual_view=None)
    ns = load_shim_functions('_vnf_register_visual_screen', '_vnf_visual_observe_screens',
        '_vnf_visual_selected_after_draw', namespace=dict(
            _vnf_runtime=runtime, vnf_player=NS(see_visuals=True),
            _vnf_visual_screens={}, _vnf_modal_overlay_screens=set(),
            _vnf_adapter_registration=lambda f: f, _VNF_NATIVE_DICT_TYPE=dict,
            _vnf_uuid_module=uuid, _vnf_clock=lambda: now[0],
            _vnf_signature_value=repr, basestring=str,
            renpy=NS(get_screen=visible.get, redraw=lambda *a: redraws.append(a)),
            _vnf_slow_text_ids=lambda s: [1] if s.slow else [],
            _vnf_request_screenshot=lambda trigger: None,
            _vnf_capture_screenshot=lambda **kw: captures.append(kw) or True))
    ns['_vnf_clock'] = lambda: now[0]
    ns['_vnf_slow_text_ids'] = lambda s: [1] if s.slow else []
    return ns, runtime, now, captures, visible, redraws


def observe(ns, text='Owned panel', **extra):
    ns['_vnf_visual_observe_screens']([dict(_tag='owned', texts=[text] if text else [],
                                         buttons=[], **extra)])


def draw(ns):
    return ns['_vnf_visual_selected_after_draw'](None)


def test_map_once_per_opening_and_page_not_per_text_change():
    ns, rt, now, captures, visible, redraws = model()
    ns['_vnf_register_visual_screen']('owned', kind='map', revision=lambda r: r.get('page'))
    observe(ns, page='a')
    assert redraws and not draw(ns)
    now[0] = .4
    assert draw(ns) and len(captures) == 1
    occurrence = rt.visual_candidate['occurrence']
    observe(ns, 'Updated counter', page='a')
    now[0] = 1
    assert not draw(ns) and rt.visual_candidate['occurrence'] == occurrence
    observe(ns, page='b')
    now[0] = 1.4
    assert draw(ns) and len(captures) == 2
    ns['_vnf_visual_observe_screens']([])
    observe(ns, page='b')
    assert rt.visual_candidate['occurrence'] != occurrence


def test_continuous_terminal_updates_have_one_fixed_deadline():
    ns, rt, now, captures, visible, _ = model()
    ns['_vnf_register_visual_screen']('owned', kind='terminal')
    visible['owned'].slow = True
    for i in range(105):
        now[0] = i / 10
        observe(ns, 'Owned line ' + str(i))
        draw(ns)
    assert len(captures) == 1
    assert captures[0]['view']['stage'] == 'sample'
    assert rt.visual_candidate['started'] == 0


def test_explicit_two_stage_terminal_and_empty_deadline():
    ns, rt, now, captures, visible, _ = model()
    ready = [False]
    ns['_vnf_register_visual_screen']('owned', kind='terminal', stages=2,
                                      readiness=lambda row: ready[0])
    observe(ns, '')
    now[0] = 11
    assert not draw(ns) and not captures
    ns['_vnf_visual_observe_screens']([])
    ready[0] = None
    visible['owned'].slow = True
    observe(ns)
    now[0] += 2.1
    assert draw(ns)
    ready[0] = True
    observe(ns, 'Owned completed content')
    assert draw(ns)
    assert [c['view']['stage'] for c in captures] == ['sample', 'settled']
    assert not draw(ns)


@pytest.mark.parametrize('change', ['gone', 'timeline', 'disabled', 'covered'])
def test_no_capture_of_vanished_or_covered_view(change):
    ns, rt, now, captures, visible, _ = model()
    ns['_vnf_register_visual_screen']('owned', kind='map')
    observe(ns)
    now[0] = .4
    if change == 'gone':
        visible.clear()
    elif change == 'timeline':
        rt.timeline_serial += 1
    elif change == 'disabled':
        ns['vnf_player'].see_visuals = False
        observe(ns)
    else:
        ns['_vnf_visual_observe_screens']([
            dict(_tag='cover', modal=True), dict(_tag='owned', texts=['Owned map'])])
    assert not draw(ns) and not captures


def view_frame(n, kind='map', anchor=None, occurrence=None, stage='sample'):
    anchor = anchor or ('%032x' % n)
    return frame(n, view_anchor=anchor, view_occurrence=occurrence or anchor,
                 view_kind=kind, view_stage=stage)


def eligible(*anchors, consumed=(), current=''):
    return dict(anchors=list(anchors), consumed=list(consumed), current_view=current)


def test_selected_map_and_terminal_survive_many_scene_samples_in_capture_order():
    history = VisualHistory()
    for i in range(1, 15):
        history.append(view_frame(i, 'map' if i == 4 else 'terminal') if i in (4, 7) else frame(i))
    page = history.snapshot(automatic=True, limit=2, eligibility=eligible(
        'view:' + '%032x' % 4, 'view:' + '%032x' % 7))
    assert [f['seq'] for f in page['visual_frames']] == [4, 7]
    assert not history.snapshot(after=page['next_cursor'], automatic=True)['visual_frames']


def test_current_view_wins_and_held_frame_is_not_budget_omission():
    history = VisualHistory()
    for i in range(1, 5):
        history.append(view_frame(i))
    anchors = ['view:' + '%032x' % n for n in (2, 3, 4)]
    page = history.snapshot(automatic=True, limit=1,
        eligibility=eligible(*anchors, current='%032x' % 2))
    assert [f['seq'] for f in page['visual_frames']] == [2]
    assert page['held_frames'] == 1 and page['omitted_frames'] == 2
    later = history.snapshot(after=page['next_cursor'], automatic=True,
        eligibility=eligible('view:' + '%032x' % 1, consumed=page['consumed_sequences']))
    assert [f['seq'] for f in later['visual_frames']] == [1]
    assert not later['has_more']


def test_completed_stage_preferred_and_oversized_frame_is_sent_alone():
    history = VisualHistory()
    occurrence = '%032x' % 1
    history.append(view_frame(1, occurrence=occurrence))
    history.append(view_frame(2, occurrence=occurrence, stage='settled'))
    page = history.snapshot(automatic=True, limit=1)
    assert [f['seq'] for f in page['visual_frames']] == [2]
    history.max_response_bytes = 1
    # A frame larger than the whole budget is delivered alone, never lost.
    assert len(history.snapshot(automatic=True)['visual_frames']) == 1


def test_selected_view_follows_screen_text_and_checkpoint_never_repeats(tmp_path):
    history = VisualHistory()
    history.append(view_frame(1))
    raw = dict(status='playing', decision={}, game_state=dict(
        visual_view=dict(anchor='%032x' % 1, kind='map'), screens=['owned'], buttons=[]))
    result = dict(text='Owned earlier narration.', screen_text='Owned current map.',
                  _presentation=presentation_from_state(raw))
    copied = dict(text=result['text'], screen_text=result['screen_text'])
    copy_presentation(copied, result)
    feed, ctx = reader(tmp_path, history)
    delivered = deliver(feed, ctx, copied)
    page = delivered['_visual_observations']
    text = copied['text'] + '\n' + copied['screen_text']
    assert interleaved_visual_items(text, delivered, page) == [('text', text), ('image', PNG)]
    fresh, fresh_ctx = reader(tmp_path, history)
    assert '_visual_observations' not in deliver(fresh, fresh_ctx, copied)


def test_future_story_anchor_held_until_delivered(tmp_path):
    from test_visual_history import visual_story_result
    history = VisualHistory()
    history.append(frame(1, after_story_id='second'))
    feed, ctx = reader(tmp_path, history)
    assert '_visual_observations' not in deliver(feed, ctx)
    result = deliver(feed, ctx, visual_story_result())
    assert result['_visual_observations']['visual_frames'][0]['after_story_id'] == 'second'


@pytest.mark.parametrize('renderer', ['state', 'wait'])
def test_button_only_render_keeps_visual_provenance_without_inventing_capability(renderer):
    from vnflight.format import format_state_text, format_wait_text
    view = dict(anchor='a' * 32, kind='map')
    data = dict(buttons=[dict(label='Owned map exit', id='exit', type='other', index=1)],
                _presentation=dict(snapshot={}, decision={}, visual_view=view))
    result = (format_state_text if renderer == 'state' else format_wait_text)(data)
    assert result['_visual_view'] == view
    assert '_presentation' not in result
    final = {}
    copy_presentation(final, result)
    assert final['_visual_view'] == view and '_presentation' not in final


def test_closing_view_requests_revealed_scene_but_covering_modal_does_not():
    ns, rt, now, captures, _, _ = model()
    requested = []
    ns['_vnf_request_screenshot'] = requested.append
    ns['_vnf_register_visual_screen']('owned', kind='map')
    observe(ns, '')  # An image-only map is still useful.
    now[0] = .4
    assert draw(ns)
    ns['_vnf_visual_observe_screens']([dict(_tag='cover', modal=True)])
    assert not requested
    observe(ns)
    now[0] = .8
    assert draw(ns)
    ns['_vnf_visual_observe_screens']([])
    assert requested == ['presentation_change']


def test_masked_input_does_not_enter_automatic_history():
    from test_shim_static import _screenshot_player, _FakeClock, _RecordingClient, _screenshot_namespace
    player, client = _screenshot_player(), _RecordingClient()
    player.see_visuals = True
    ns, _ = _screenshot_namespace(_FakeClock(), client, player, lambda: b'owned pixels')
    ns['_vnf_request'] = NS(poll_scope=NS(input_masked=True))
    ns['_vnf_capture_screenshot'](triggers=['selected_view'])
    assert not client.pushes


def test_two_stage_unknown_reveal_keeps_second_opportunity_until_deadline():
    ns, rt, now, captures, _, _ = model()
    ns['_vnf_register_visual_screen']('owned', kind='terminal', stages=2)
    observe(ns, 'Owned partial content')
    now[0] = 2.1
    assert draw(ns) and len(captures) == 1
    now[0] = 2.3
    assert not draw(ns)
    observe(ns, 'Owned later content')
    now[0] = 10.1
    assert draw(ns) and len(captures) == 2
    assert [c['view']['stage'] for c in captures] == ['sample', 'sample']


def test_faulty_hint_cannot_keep_an_old_candidate():
    ns, rt, now, captures, _, _ = model()
    def readiness(row):
        if row['texts'] == ['Owned later page']:
            raise ValueError('owned invalid hint')
        return None
    ns['_vnf_register_visual_screen']('owned', readiness=readiness)
    observe(ns)
    with pytest.raises(ValueError):
        observe(ns, 'Owned later page')
    now[0] = 3
    assert rt.visual_view is None and not draw(ns) and not captures


@pytest.mark.parametrize('with_button', [False, True])
def test_visual_revision_publishes_anchor_without_changing_action_binding(with_button):
    from screen_snapshot_helpers import snapshot_pipeline, Container, Button, Return
    from vnflight.client import actionable_state_snapshot
    f = snapshot_pipeline()
    ns = f.ns
    revision = ['a']
    ns['vnf_player'].see_visuals = True
    # A view is announced only when capture can take its picture.
    ns['vnf_player'].screenshot_enabled = True
    ns['_vnf_visual_screens'] = {'owned': ('map', 1, None, lambda row: revision[0], None)}
    ns['_vnf_uuid_module'] = uuid
    ns['renpy'].get_screen = f.p.screens.get
    ns['renpy'].redraw = lambda *a: None
    root = Container(*([Button('Owned exit', Return('owned'))] if with_button else []))
    root.modal = False
    f.p.screens['owned'] = root
    for _ in range(4):
        ns['_vnf_runtime']._vnf_last_scrape_time = None
        ns['_vnf_scrape_visible_screens']()
    before = f.reader.state()
    revision[0] = 'b'
    ns['_vnf_runtime']._vnf_last_scrape_time = None
    ns['_vnf_scrape_visible_screens']()
    after = f.reader.state()
    assert before['game_state']['visual_view']['anchor'] != after['game_state']['visual_view']['anchor']
    assert actionable_state_snapshot(before) == actionable_state_snapshot(after)
