"""A text link is its native widget, focus argument, target and style callback."""
from format_helpers import patch_text_interface
import uuid
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions
from vnflight import format as vnflight_format


TEXT, TAG, PARAGRAPH = 1, 2, 3


class Text:
    mask = None
    slow = False

    def get_layout(self):
        return self.layout


def environment(legacy=False):
    context = NS(current="line", scene_lists=NS(focused=None))
    owner, root = NS(), NS()
    context_ref = [context]
    called = []
    widget = Text()
    widget.text = ['Read {a=glossary}Nova{/a} or {a=https://example.invalid}Visit{/a}']
    widget.tokens = [(TEXT, "Read "), (TAG, "a=glossary"), (TEXT, "Nova"), (TAG, "/a"),
                     (TEXT, " or "), (TAG, "a=https://example.invalid"), (TEXT, "Visit"), (TAG, "/a")]
    widget.layout = NS(hyperlink_targets={1: "glossary", 2: "https://example.invalid"})
    widget.style = NS(hyperlink_functions=(None, lambda target: called.append(target), None),
                      slow_abortable=True)
    if not legacy:
        widget.hyperlink_sensitive = lambda target: True
    focuses = [NS(widget=widget, arg=i, screen=owner, x=(i - 1) * 100, y=0, w=80, h=20)
               for i in (1, 2)]
    focus = NS(focus_list=focuses, argument='previous')
    covered = set()
    def hit(x, y, _screen):
        for entry in focus.focus_list:
            if entry.x <= x < entry.x + entry.w and entry.y <= y < entry.y + entry.h:
                return (object(), None, entry.screen) if entry.arg in covered else (entry.widget, entry.arg, entry.screen)
        return None
    snapshot = ([('screens', 'say', root, owner, True, False)], [root])
    runtime = NS(hyperlink_bindings={}, timeline_serial=1, _vnf_auto_advance_active=True)
    renpy = NS(text=NS(text=NS(Text=Text), textsupport=NS(TEXT=TEXT, TAG=TAG, PARAGRAPH=PARAGRAPH)),
        config=NS(hyperlink_protocol='call_in_new_context',
                  hyperlink_handlers={p: object() for p in ('call_in_new_context', 'show', 'showmenu', 'call', 'jump')}),
        display=NS(focus=focus, render=NS(screen_render=NS(focus_at_point=hit))),
        game=NS(context=lambda: context_ref[0]))
    ns = load_shim_functions('_vnf_live_button_action', '_vnf_build_interactions',
        '_vnf_bind_interaction_revisions', '_vnf_locator_reachable', namespace={
        'renpy': renpy, '_vnf_runtime': runtime, '_vnf_uuid_module': uuid,
        '_vnf_focus_snapshot_is_current': lambda: True, '_vnf_text': str,
        '_VNF_CONTROL_EXCEPTIONS': (), 'basestring': str,
        'vnf_player': NS(enabled=True, external_links='return', dialogue_advance_mode='afm'),
    })
    ns['_vnf_screen_input_snapshot'] = lambda: snapshot
    ns['_vnf_screen_root_blocker'] = lambda candidate, *args: None if candidate is root else 'absent'
    p = NS(ns=ns, widget=widget, runtime=runtime, owner=owner, root=root, context=context,
        context_ref=context_ref, called=called, renpy=renpy, snapshot=snapshot,
        focus=focus, covered=covered, rows=lambda: ns['_vnf_hyperlink_rows'](snapshot))
    from sdk_hyperlink_contracts import install
    install(p, '6.99.4' if legacy else '8.5.2')
    return p


@pytest.mark.parametrize('legacy', [False, True])
def test_links_use_native_subfocus_and_callback_with_stable_identity(legacy):
    p = environment(legacy)
    first, second = p.rows()
    assert [first['label'], second['label']] == ['Nova', 'Visit']
    assert first['_wait_after_action'] and not second['_wait_after_action']
    assert 'external link: https://example.invalid' == second['annotation']
    assert not p.called
    again = p.rows()
    assert again[0]['_native_locator'] is first['_native_locator']
    owners, widgets, assessments = [], [], []
    action = p.ns['_vnf_live_button_action'](first['_action_obj'], 'say', first['_native_locator'],
        screen_owner=owners, live_widget=widgets, binding_assessment=assessments)
    assert owners == [p.owner] and widgets == [p.widget] and assessments == ['matched']
    action()
    assert p.called == ['glossary']
    assert p.focus.argument == 'previous' and p.context.scene_lists.focused is None
    assert p.runtime._vnf_last_visible_scrape_hash is None


def test_wrapped_link_rectangles_are_one_control_and_distinct_args_do_not_borrow_hits():
    p = environment()
    p.focus.focus_list.append(NS(**vars(p.focus.focus_list[0])))
    assert len(p.rows()) == 2
    p.covered.add(1)
    assert [r['label'] for r in p.rows()] == ['Visit']
    p.covered.add(2)
    assert p.rows() == []


@pytest.mark.parametrize('change', ['target', 'callback', 'label', 'context', 'timeline', 'node',
                                  'owner', 'focus', 'modal', 'sensitivity', 'slow_text', 'policy'])
def test_stale_or_blocked_link_never_executes(change):
    p = environment()
    row = p.rows()[0]
    if change == 'target': p.widget.layout.hyperlink_targets[1] = 'different'
    elif change == 'callback': p.widget.style.hyperlink_functions = (None, lambda target: None, None)
    elif change == 'label': p.widget.tokens[2] = (TEXT, 'Changed')
    elif change == 'context': p.context_ref[0] = NS(current='line')
    elif change == 'timeline': p.runtime.timeline_serial += 1
    elif change == 'node': p.context.current = 'another-line'
    elif change == 'owner': p.focus.focus_list[0].screen = NS()
    elif change == 'focus': p.focus.focus_list[:] = p.focus.focus_list[1:]
    elif change == 'modal': p.covered.add(1)
    elif change == 'sensitivity': p.widget.hyperlink_sensitive = lambda target: False
    elif change == 'slow_text': p.widget.slow = True
    elif change == 'policy': p.renpy.config.hyperlink_protocol = 'jump'
    refusal = []
    assert p.ns['_vnf_live_button_action'](row['_action_obj'], 'say', row['_native_locator'], refusal=refusal) is None
    assert refusal == ['interaction_not_current']
    assert not p.called


def test_disabled_link_is_visible_but_unnumbered_and_cannot_execute():
    p = environment()
    p.widget.hyperlink_sensitive = lambda target: target != 'glossary'
    row = p.rows()[0]
    assert row['disabled'] is True
    assert p.ns['_vnf_locator_reachable'](row['_native_locator'], p.snapshot, False)
    assert not p.ns['_vnf_locator_reachable'](row['_native_locator'], p.snapshot)
    with pytest.raises(ValueError, match='changed'):
        row['_action_obj']()
    assert not p.called


def test_external_return_never_calls_game_or_browser_and_override_calls_style():
    p = environment()
    row = p.rows()[1]
    with pytest.raises(p.ns['_VNFExternalLinkReturned']) as result:
        row['_action_obj']()
    assert result.value.result['urls'] == ['https://example.invalid']
    assert result.value.result['opened'] is False
    assert result.value.result['execution_applied'] is False
    assert not p.called
    p.ns['vnf_player'].external_links = 'open'
    row['_action_obj']()
    assert p.called == ['https://example.invalid']


@pytest.mark.parametrize('target,kind', [('jump:end', 'story'), ('call:end', 'story'),
    ('show:help', 'opens'), ('showmenu:help', 'opens'), ('glossary', 'opens'),
    ('custom:help', 'game'), ('unknown:help', 'external')])
def test_protocol_classification_never_replaces_the_style_handler(target, kind):
    p = environment()
    p.renpy.config.hyperlink_handlers['custom'] = lambda name: p.called.append('custom:' + name)
    p.widget.layout.hyperlink_targets[1] = target
    row = p.rows()[0]
    assert row['_native_locator'][14][1]['kind'] == kind
    if kind != 'external':
        row['_action_obj']()
        assert p.called == [target]


def test_token_labels_do_not_resubstitute_reclean_or_publish_hidden_spans():
    p = environment()
    p.widget.tokens = [(TAG, 'a=glossary'), (TEXT, 'Name {A} [literal]'),
        (TAG, 'alt'), (TAG, 'b'), (TEXT, 'secret'), (TAG, '/b'), (TAG, '/alt'),
        (TAG, 'rt'), (TEXT, 'ruby'), (TAG, '/rt'), (TAG, 'p'), (TEXT, 'next'),
        (TAG, 'done'), (TEXT, 'unseen'), (TAG, '/a')]
    assert p.rows()[0]['label'] == 'Name {A} [literal]\nnext'


def test_ended_link_and_native_control_transfer_preserve_engine_outcome():
    p = environment()
    class Jump(BaseException): pass
    def callback(target): raise Jump()
    p.widget.style.hyperlink_functions = (None, callback, None)
    with pytest.raises(Jump):
        p.rows()[0]['_action_obj']()
    assert p.runtime._vnf_last_visible_scrape_hash is None
    p.widget.mask = '*'
    assert p.rows() == []


def test_callback_observes_the_correct_native_link_focus():
    p = environment()
    seen = []
    def callback(target):
        seen.append((p.context.scene_lists.focused, p.focus.argument, target))
    p.widget.style.hyperlink_functions = (None, callback, None)
    p.rows()[0]['_action_obj']()
    assert seen == [(p.widget, 1, 'glossary')]
    assert p.context.scene_lists.focused is None and p.focus.argument == 'previous'


def test_broken_sensitivity_refuses_without_running_the_callback():
    p = environment()
    row = p.rows()[0]
    def check(target): raise ValueError('game sensitivity failed')
    p.widget.hyperlink_sensitive = check
    assert p.ns['_vnf_live_button_action'](row['_action_obj'], 'say', row['_native_locator']) is None
    assert not p.called


@pytest.mark.parametrize('target,returned', [('glossary', False), ('https://example.invalid', True)])
def test_published_link_crosses_bridge_surface_and_native_executor(target, returned):
    from test_native_focus_actions import focus_setup
    from vnflight.format import build_state_data, format_state_text
    p = focus_setup()
    ns, renpy = p.ns, p.ns['renpy']
    text = Text()
    text.tokens = [(TAG, 'a=' + target), (TEXT, 'Owned link'), (TAG, '/a')]
    text.layout = NS(hyperlink_targets={1: target})
    text.style = NS(hyperlink_functions=(None,
        lambda value: p.effects.append((value, renpy.current_screen() is p.owner)), None), slow_abortable=True)
    renpy.text.text = NS(Text=Text)
    renpy.text.textsupport = NS(TEXT=TEXT, TAG=TAG, PARAGRAPH=PARAGRAPH)
    from sdk_hyperlink_contracts import install
    install(NS(renpy=renpy, widget=text, ns=ns, runtime=ns['_vnf_runtime'], called=p.effects))
    renpy.call_in_new_context = lambda value: p.effects.append((value, renpy.current_screen() is p.owner))
    renpy.config.hyperlink_protocol = 'call_in_new_context'
    renpy.display.focus.focus_list = [NS(widget=text, arg=1, screen=p.owner, x=20, y=30, w=90, h=25)]
    renpy.display.render = NS(screen_render=NS(focus_at_point=lambda x, y, owner:
        (text, 1, p.owner) if 20 <= x < 110 and 30 <= y < 55 else None))
    ns['_vnf_uuid_module'] = uuid
    ns['vnf_player'].external_links = 'return'
    rows = ns['_vnf_hyperlink_rows'](ns['_vnf_screen_input_snapshot']())
    ns['_vnf_push_game_state'](dict(texts=['Owned link'], choices=[], value_map={}, buttons=rows),
        [], [], inventory_stats=([], {}, p.e.p.env['now']))
    public = format_state_text(build_state_data(p.e.p.bridge.get_state()), fmt='json')
    control = next(row for row in public['controls'] if row['label'] == 'Owned link')
    decision = next(row for row in public['_decision_interactions'] if row['id'] == control['id'])
    assert decision['binding_support'] == 'snapshot' and decision['binding_revision'] > 0
    ns['_vnf_cmd_act']('act', dict(id=control['id'], nonce='target-hover'))
    assert ns['_vnf_runtime']._vnf_native_action_queue is not None
    ns['_vnf_execute_native_action_once']()
    receipts = p.ending()
    assert receipts and receipts[-1]['success'] is True
    assert renpy.current_screen() is p.poller
    if returned:
        assert p.effects == []
        assert receipts[-1]['urls'] == [target] and receipts[-1]['opened'] is False
    else:
        assert p.effects == [(target, True)]


def test_pacing_holds_only_links_in_the_current_dialogue_not_persistent_hud():
    p = environment()
    owner = {'text': p.widget.text[0], 'widget': p.widget}
    p.ns['_vnf_presented_say'] = lambda: owner
    waiting = p.ns['_vnf_dialogue_links_waiting']
    assert waiting()
    p.ns['_vnf_focus_snapshot_is_current'] = lambda: False
    assert waiting()  # Auto-advance cannot beat the first draw.
    p.ns['_vnf_focus_snapshot_is_current'] = lambda: True
    owner['text'] = 'Different {a=glossary}dialogue{/a}'
    owner['widget'] = Text()
    assert not waiting()
    owner['text'] = 'Ordinary line'
    assert not waiting()
    owner['text'] = p.widget.text[0]
    owner['widget'] = p.widget
    p.covered.update((1, 2))
    assert not waiting()
    p.covered.clear()
    p.widget.hyperlink_sensitive = lambda target: False
    assert not waiting()


@pytest.mark.parametrize('native_result', [True, False, None])
def test_native_afm_obeys_game_callback_and_holds_current_link(native_result):
    p = environment()
    p.ns['_vnf_presented_say'] = lambda: {'text': p.widget.text[0], 'widget': p.widget}
    calls = []
    def original():
        calls.append('original')
        return native_result
    afm = p.ns['_vnf_wrap_hyperlink_afm'](original)
    assert not afm()
    assert calls == ['original']
    p.ns['vnf_player'].enabled = False
    assert afm() is native_result
    p.ns['vnf_player'].enabled = True
    p.ns['_vnf_presented_say'] = lambda: {'text': 'Ordinary line'}
    assert afm() is native_result


def test_afm_preserves_game_errors_and_legacy_none_callback():
    p = environment()
    p.ns['_vnf_presented_say'] = lambda: {'text': p.widget.text[0], 'widget': p.widget}
    def broken(): raise ValueError('game afm failure')
    with pytest.raises(ValueError, match='game afm failure'):
        p.ns['_vnf_wrap_hyperlink_afm'](broken)()
    afm = p.ns['_vnf_wrap_hyperlink_afm'](None)
    assert afm() is False
    p.ns['vnf_player'].enabled = False
    assert afm() is True


def test_periodic_dialogue_pacing_leaves_a_live_link_available():
    p = environment()
    from test_shim_static import exec_shim_nodes, shim_nodes
    exec_shim_nodes(shim_nodes('_vnf_periodic_auto_advance'), p.ns)
    p.ns['_vnf_screen_input_snapshot'] = lambda: p.snapshot
    p.ns['_vnf_screen_root_blocker'] = lambda candidate, *args: None if candidate is p.root else 'absent'
    p.ns['_vnf_presented_say'] = lambda: {'text': p.widget.text[0], 'widget': p.widget}
    p.ns['vnf_player'].auto_advance = True
    p.runtime._vnf_auto_advance_active = True
    # Reaching ordinary dismissal would require the rest of the interaction.
    # The real link proof must stop it before that, without queueing an action.
    p.ns['_vnf_interaction_owner'] = lambda: pytest.fail('Auto-advance passed the link hold')
    p.ns['_vnf_periodic_auto_advance']()
    assert not p.called


@pytest.mark.parametrize('fmt', ['text', 'json', 'quiet'])
def test_link_pacing_is_a_decision_with_an_explicit_way_to_continue(fmt, monkeypatch):
    patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
    from vnflight.lifecycle import held_for_advance
    from vnflight.format import build_state_data, format_state_text, format_wait_text
    status = dict(pause_reason='dialogue_links', auto_advance_requested=True, mode='external')
    raw = dict(status='running', context={'context': 'in_game'},
               game_state=dict(playback_status=status, interactions=[]))
    assert held_for_advance(raw)
    for result in (format_state_text(build_state_data(raw), fmt=fmt),
                   format_wait_text(dict(playback_status=status), fmt=fmt)):
        assert 'act()' in result['pacing_guidance'] and 'advance()' in result['pacing_guidance']
        assert 'Waiting alone keeps the line open' in result['pacing_guidance']
    raw['status'] = 'ended'
    assert not held_for_advance(raw)


@pytest.mark.parametrize('version', ['6.99.12', '7.5.2', '8.5.2'])
def test_link_whose_callback_changed_in_place_is_a_new_control(version, monkeypatch):
    """A game can change the destination of the same SDK callback object."""
    from sdk_action_bindings import install
    p = environment(legacy=version == '6.99.12')
    sdk = install(p.ns, version)
    if not hasattr(sdk, 'Partial'):
        # The 6.99 Curry call is Python 2 code; only its call runs differently here.
        monkeypatch.setattr(sdk.Curry, '__call__', lambda self, *args, **kwargs: self.callable(
            *(self.args + args), **dict(self.kwargs, **kwargs)))
    effects = []

    def show_entry(target, chapter=None):
        effects.append((chapter, target))

    curried = getattr(sdk, 'Partial', None) or sdk.Curry
    callback = curried(show_entry, chapter='one')
    p.widget.style.hyperlink_functions = (None, callback, None)

    def click(row):
        refused = []
        action = p.ns['_vnf_live_button_action'](
            row['_action_obj'], 'say', row['_native_locator'], refusal=refused)
        if action is None:
            return refused
        action()
        return 'clicked'

    first = p.rows()[0]
    assert p.rows()[0]['id'] == first['id']  # Unchanged: the same control.
    assert click(first) == 'clicked'
    getattr(callback, 'keywords', None) is not None and callback.keywords.update(chapter='two')
    getattr(callback, 'keywords', None) is None and callback.kwargs.update(chapter='two')
    assert click(first) == ['binding_changed']
    fresh = p.rows()[0]
    assert fresh['id'] != first['id']
    assert [click(p.rows()[0]) for _ in range(2)] == ['clicked', 'clicked']
    assert p.rows()[0]['id'] == fresh['id']
    assert click(first) == ['binding_changed']  # The old ID stays invalid.
    assert effects == [('one', 'glossary'), ('two', 'glossary'), ('two', 'glossary')]


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("draw_first", [False, True])
def test_external_only_dialogue_delivers_destination_once_without_holding(legacy, draw_first):
    p = environment(legacy)
    owner = {"text": p.widget.text[0], "widget": p.widget}
    story = []
    p.ns["_vnf_presented_say"] = lambda: owner
    p.ns["_vnf_publish_narration"] = lambda text: story.append(text) or True
    p.ns["vnf_player"].auto_advance = True
    waiting = p.ns["_vnf_dialogue_links_waiting"]
    assert waiting() and len(p.rows()) == 2 and not story
    p.covered.add(1)
    if draw_first:
        assert not p.rows()
    assert not waiting() and not p.rows() and not waiting()
    assert story == ["[external link: https://example.invalid]"]
    assert not p.called
    p.ns["vnf_player"].auto_advance = False
    assert len(p.rows()) == 1


def test_link_tokens_survive_an_incomplete_draw_before_the_first_focus_rectangle():
    p = environment()
    owner = {"text": p.widget.text[0], "widget": p.widget}
    p.ns["_vnf_presented_say"] = lambda: owner
    p.ns["vnf_player"].auto_advance = True
    p.widget.slow = True
    p.focus.focus_list = []
    waiting = p.ns["_vnf_dialogue_links_waiting"]
    assert waiting() == "dialogue_revealing"
    p.widget.tokens = [(TEXT, "Ordinary line")]
    assert not waiting()


@pytest.mark.parametrize("legacy", [False, True])
def test_external_focus_with_stuck_slow_neither_holds_nor_authorizes_a_click(legacy):
    p = environment(legacy)
    owner = {"text": p.widget.text[0], "widget": p.widget}
    story = []
    p.ns["_vnf_presented_say"] = lambda: owner
    p.ns["_vnf_publish_narration"] = lambda text: story.append(text) or True
    p.ns["vnf_player"].auto_advance = True
    p.widget.slow = True
    waiting = p.ns["_vnf_dialogue_links_waiting"]
    assert waiting() == "dialogue_revealing"  # Mixed with a game link.
    p.focus.focus_list.pop(0)
    assert waiting() == "dialogue_revealing" and not story  # Missing a focus.
    p.widget.tokens = p.widget.tokens[5:]
    p.widget.layout.hyperlink_targets = {1: "https://example.invalid"}
    p.focus.focus_list[0].arg = 1
    assert not waiting() and not waiting()
    assert story == ["[external link: https://example.invalid]"]
    assert all(row["disabled"] for row in p.rows()) and not p.called


@pytest.mark.parametrize("held", ["rewind", "disabled", "manual", "afm"])
def test_a_paused_reader_keeps_the_external_control(held):
    p = environment()
    owner = {"text": p.widget.text[0], "widget": p.widget}
    story = []
    p.covered.add(1)
    p.ns["_vnf_presented_say"] = lambda: owner
    p.ns["_vnf_publish_narration"] = lambda text: story.append(text) or True
    p.ns["vnf_player"].auto_advance = True
    p.ns["vnf_player"].enabled = held != "disabled"
    p.runtime._vnf_auto_advance_active = held != "manual"
    p.runtime.rewind_hold = {} if held == "rewind" else None
    p.runtime.preference_claims = {"afm_enable": {"auto_advance": (1, True)}}
    p.renpy.game.preferences = NS(afm_enable=held != "afm", afm_time=3)
    p.ns["_vnf_dialogue_links_waiting"]()
    assert len(p.rows()) == 1 and not story
    if held == "afm":
        p.ns["_vnf_current_pause"] = lambda: None
        p.ns["_vnf_dialogue_links_waiting"] = lambda: pytest.fail("paused")
        assert p.ns["_vnf_playback_status"]()["pause_reason"] == "native_afm_disabled"


@pytest.mark.parametrize("awaits", [True, False])
def test_link_reveal_is_a_passage_even_with_toolbar(awaits):
    from vnflight import client, handlers
    status = dict(auto_advance_requested=True, native_afm_enabled=True, line_awaits_click=awaits)
    row = dict(source="button", screen="_focus_list", action_names=["ShowMenu"], actions=["ShowMenu"])
    frame = dict(playback_status=status)
    rendered = dict(_data=dict(frame, _interactions=[row]))
    for reason, active in (("dialogue_revealing", True), ("dialogue_links", False)):
        status["pause_reason"] = reason
        assert client._only_playback_shortcuts(dict(buttons=[row]), frame) is active
        assert handlers._owned_passage_continues(rendered) is active
