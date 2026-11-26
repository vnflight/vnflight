"""A surviving dialogue widget and closing sample keep the completed draw's identity."""
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions
from test_visual_closing import closing
from test_advance_attribution import dialogue, SDK


def model():
    context, text = object(), NS(children=[])
    root = NS(children=[text])
    rt = NS(timeline_serial=1, key_event_frame=(root, context, 1),
            visual_say=(1, context, text, 'drawn-line'), say_owner=None)
    ns = load_shim_functions('_vnf_visual_drawn_story', namespace=dict(
        _vnf_runtime=rt, renpy=NS(game=NS(context=lambda: context)),
        _vnf_displayable_children=lambda node: node.children,
        _vnf_bi_id=id, _VNF_CONTROL_EXCEPTIONS=(KeyboardInterrupt,)))
    return ns, rt, root, text, context


def test_drawn_dialogue_survives_its_interaction_scope():
    ns, rt, root, text, context = model()
    assert rt.say_owner is None
    assert ns['_vnf_visual_drawn_story']() == 'drawn-line'


@pytest.mark.parametrize('change', ['timeline', 'context', 'empty', 'removed', 'same_text'])
def test_old_dialogue_does_not_anchor_a_different_frame(change):
    ns, rt, root, text, context = model()
    if change == 'timeline': rt.timeline_serial += 1
    if change == 'context': rt.key_event_frame = (root, object(), 1)
    if change == 'empty': rt.key_event_frame = None
    if change == 'removed': root.children = []
    if change == 'same_text': root.children = [NS(children=[])]
    assert ns['_vnf_visual_drawn_story']() is None


def test_show_done_resolves_widget_before_a_later_screen_reuses_its_name():
    p, _, _, _, _, _ = dialogue('8.5.2')
    p.ns['vnf_player'].see_visuals = True
    text = NS(children=[])
    p.renpy.display.screen = NS(get_widget=lambda *a: text)
    p.runtime.say_owner = dict(context=p.context, shown_serial=0, interactive=True,
        widget=('say', 'what', 'screens'), visual_story=(p.runtime.timeline_serial, 'drawn-line'))
    p.ns['_vnf_character_callback']('show_done', interact=True, type='say')
    assert p.runtime.visual_say[2] is text
    # Even before the first draw, the locator's later value is irrelevant.
    replacement = NS(children=[])
    p.renpy.display.screen.get_widget = lambda *a: replacement
    p.runtime.key_event_frame = (NS(children=[replacement]), p.context, p.runtime.timeline_serial)
    ns = load_shim_functions('_vnf_visual_drawn_story', namespace=dict(
        _vnf_runtime=p.runtime, renpy=p.renpy, _vnf_displayable_children=lambda n: n.children))
    assert ns['_vnf_visual_drawn_story']() is None


def test_closing_capture_uses_prior_draw_not_later_active_dialogue():
    ns, rt, interface, captures, visible = closing()
    draw_globals = ns['_vnf_visual_selected_after_draw'].__globals__
    draw_globals['_vnf_visual_drawn_story'] = lambda: 'completed-line'
    ns['_vnf_visual_selected_after_draw'](interface)
    # The game has left this Say and begun the next, without drawing it yet.
    draw_globals['_vnf_visual_drawn_story'] = lambda: 'undrawn-next-line'
    assert ns['_vnf_finish_visual_view']('owned')
    assert captures[-1]['view']['after_story_id'] == 'completed-line'


@pytest.mark.parametrize('version', SDK)
def test_show_done_remembers_visual_owner_after_say_cleanup(version):
    p, _, _, say, _, story = dialogue(version)
    p.ns['vnf_player'].see_visuals = True
    say('Owned visible thought.')
    assert p.runtime.say_owner is None
    assert p.runtime.visual_say[:2] == (p.runtime.timeline_serial, p.context)
    assert p.runtime.visual_say[3] == story('Owned visible thought.')['story_id']
