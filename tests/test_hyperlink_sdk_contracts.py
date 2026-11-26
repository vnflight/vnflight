"""SDK6/newer hyperlink contracts using exact extracted, owned engine code."""
from types import SimpleNamespace as NS

import pytest

from sdk_hyperlink_contracts import RECORDS, execute, install
from test_hyperlink_controls import environment, Text, TEXT, TAG, PARAGRAPH
from test_shim_static import exec_shim_nodes, shim_nodes


@pytest.mark.parametrize('version', RECORDS)
@pytest.mark.parametrize('target', ['glossary', 'jump:end', 'https://example.invalid/owned'])
def test_default_dispatch_and_sdk6_missing_settings(version, target, monkeypatch):
    p = environment()
    env = install(p, version)
    opened = []
    monkeypatch.setattr('webbrowser.open', opened.append)
    p.renpy.open_url = opened.append
    p.widget.layout.hyperlink_targets[1] = target
    row = p.rows()[0]
    expected_external = ':' in target and (version == '6.99.4' or target.startswith('https:'))
    assert (row['_native_locator'][14][1]['kind'] == 'external') is expected_external
    assert p.ns['_vnf_hyperlink_assessment'](row['_native_locator']) == 'matched'
    if expected_external:
        with pytest.raises(p.ns['_VNFExternalLinkReturned']):
            p.ns['_vnf_run_agent_action'](row['_action_obj'])
        assert not p.called and not opened
    else:
        p.ns['_vnf_run_agent_action'](row['_action_obj'])
        assert p.called == [target]
    p.called.clear()
    env['hyperlink_function'](target)
    assert (opened == [target]) is expected_external
    if version == '6.99.4':
        assert not hasattr(p.renpy.config, 'hyperlink_handlers')
        assert not hasattr(p.renpy.config, 'hyperlink_protocol')


@pytest.mark.parametrize('version', RECORDS)
@pytest.mark.parametrize('strict', [False, True])
def test_custom_protocol_runs_only_with_truthful_callback_binding(version, strict):
    p = environment()
    install(p, version)
    class Callback:
        effect = 'old'
        def __call__(self, target):
            p.called.append((target, self.effect))
    callback = Callback()
    p.widget.style.hyperlink_functions = (None, callback, None)
    p.widget.layout.hyperlink_targets[1] = 'glossary:nova'
    row = p.rows()[0]
    assert row['annotation'] == 'link: game-defined action'
    callback.effect = 'new'
    p.ns['vnf_player'].strict_action_bindings = strict
    proof, refusal = [], []
    action = p.ns['_vnf_live_button_action'](row['_action_obj'], 'say', row['_native_locator'],
        binding_assessment=proof, refusal=refusal)
    if strict:
        assert action is None and refusal == ['binding_unproven'] and not proof
        assert not p.called
    else:
        assert proof == ['unverified']
        p.ns['_vnf_run_agent_action'](action)
        assert p.called == [('glossary:nova', 'new')]


@pytest.mark.parametrize('version', [v for v in RECORDS if v != '6.99.4'])
def test_changing_default_handler_retires_observed_binding(version):
    p = environment()
    install(p, version)
    row = p.rows()[0]
    p.renpy.config.hyperlink_handlers['call_in_new_context'] = lambda target: p.called.append('replacement')
    refusal = []
    assert p.ns['_vnf_live_button_action'](row['_action_obj'], 'say', row['_native_locator'], refusal=refusal) is None
    assert refusal == ['interaction_not_current']
    fresh = p.rows()[0]
    assert fresh['id'] != row['id']
    assert p.ns['_vnf_hyperlink_assessment'](fresh['_native_locator']) == 'unverified'
    assert not p.called


@pytest.mark.parametrize('version', RECORDS)
def test_native_text_activation_sound_matches_exact_sdk_event(version):
    p = environment()
    env = install(p, version)
    observed = []
    p.renpy.call_in_new_context = lambda target: observed.append(('callback', target))
    p.renpy.exports.play = lambda sound: observed.append(('sound', sound))
    p.widget.style.activate_sound = 'owned-click.ogg'
    p.widget.slow_done = None
    p.widget.displayable_offsets = []
    p.widget.layout.displayable_blits = []
    p.widget.layout.redraw_typewriter = lambda st: None
    p.widget.is_focused = lambda: True
    p.widget.hyperlink_sensitive = lambda target: True
    p.focus.argument = 1
    p.renpy.display.behavior = NS(map_event=lambda event, name: name == 'button_select')
    p.renpy.display.core = NS(IgnoreEvent=type('IgnoreEvent', (Exception,), {}), TIMEEVENT=9)
    try:
        env['event'](p.widget, NS(type=3), 1, 1, 0)
    except p.renpy.display.core.IgnoreEvent:
        pass
    native = list(observed)
    observed.clear()
    p.ns['_vnf_run_agent_action'](p.rows()[0]['_action_obj'], activate_widget=p.widget)
    assert observed == native
    assert native == ([] if version == '6.99.4' else [('sound', 'owned-click.ogg')]) + [('callback', 'glossary')]


@pytest.mark.parametrize('version', RECORDS)
def test_processed_custom_tag_link_holds_current_say_only(version):
    p = environment()
    install(p, version)
    p.widget.text = ['Read {term=glossary}Nova{/term}.']
    p.renpy.config.custom_text_tags = {'term': lambda tag, value, contents:
        [(TAG, 'a=' + value)] + contents + [(TAG, '/a')]}
    p.renpy.config.self_closing_custom_text_tags = {}
    p.renpy.config.replace_text = None
    env = dict(renpy=p.renpy, TEXT=TEXT, TAG=TAG, unicode=str)
    execute(version, 'apply_custom_tags', env)
    processor = env['apply_custom_tags']
    tokens = [(TEXT, 'Read '), (TAG, 'term=glossary'), (TEXT, 'Nova'), (TAG, '/term')]
    p.widget.tokens = processor(p.widget, tokens) if 'self' in processor.__code__.co_varnames[:1] else processor(tokens)
    owner = {'text': p.widget.text[0], 'widget': p.widget}
    p.ns['_vnf_presented_say'] = lambda: owner
    assert p.ns['_vnf_dialogue_links_waiting']()
    assert p.ns['_vnf_wrap_hyperlink_afm'](lambda: True)() is False
    owner['widget'] = Text()  # HUD keeps its link; the current say has none.
    assert not p.ns['_vnf_dialogue_links_waiting']()


def test_native_predicted_extend_suffix_keeps_visible_link_and_omits_done_links():
    p = environment()
    raw = p.widget.text[0]
    p.widget.update = lambda: None
    p.renpy.config.scry_extend = True
    p.renpy.ast = NS(DoesNotExtend=object())
    p.renpy.substitutions = NS(substitute=lambda text, **kw: (text, False))
    tail = NS(extend_text=' The next part.', next=lambda: None)
    p.renpy.exports.scry = lambda: NS(next=lambda: tail)
    env = dict(renpy=p.renpy, extend_text='', last_pause=True, ctc_pause=None,
        what_text=p.widget, what_string=raw, afm_start=0, start=0, end=len(raw), slow=False, slow_done=None)
    execute('8.5.2', 'predict_extend', env)
    execute('8.5.2', 'apply_extend', env)
    assert p.widget.text[0] != raw
    p.ns['_vnf_presented_say'] = lambda: {'text': raw, 'widget': p.widget}
    assert p.ns['_vnf_dialogue_links_waiting']()
    p.widget.tokens = [(TEXT, 'Ordinary visible text'), (TAG, 'done'),
        (TAG, 'a=glossary'), (TEXT, 'Hidden prediction'), (TAG, '/a')]
    assert p.rows() == []
    assert not p.ns['_vnf_dialogue_links_waiting']()


@pytest.mark.parametrize('keyword', [False, True])
@pytest.mark.parametrize('screen_reference', [False, True])
def test_display_say_retains_native_show_result_for_processed_link_pacing(keyword, screen_reference):
    p = environment()
    exec_shim_nodes(shim_nodes('_vnf_wrap_display_say'), p.ns)
    p.ns['_vnf_screen_input_snapshot'] = lambda: p.snapshot
    p.ns['_vnf_screen_root_blocker'] = lambda root, *args: None
    p.ns['_vnf_focus_snapshot_is_current'] = lambda: True
    p.ns['_vnf_presented_say'] = lambda: p.runtime.say_owner
    reference = ('say', 'what', 'screens') if screen_reference else p.widget
    p.renpy.display.screen = NS(get_widget=lambda *key: p.widget if key == reference else None)
    previous = p.runtime.say_owner = {'text': 'parent'}
    shown = []
    def show(who, what):
        shown.append((who, what))
        return reference
    def native(who, what, show_function):
        result = show_function(who, what)
        assert result is reference
        assert p.runtime.say_owner['widget'] is reference
        assert p.ns['_vnf_dialogue_links_waiting']()
        return 'native result'
    wrapper = p.ns['_vnf_wrap_display_say'](native)
    # The source has no literal a-tag; the native Text already owns processed
    # tokens. The production wrapper must capture its show result unchanged.
    args = ('speaker', '{term=glossary}Nova{/term}')
    result = wrapper(*args, show_function=show) if keyword else wrapper(*(args + (show,)))
    assert result == 'native result' and shown == [args]
    assert p.runtime.say_owner is previous


def test_custom_callback_browser_attempt_is_still_returned_and_escaped_text_has_no_link():
    p = environment()
    p.widget.layout.hyperlink_targets[1] = 'glossary:nova'
    opened = []
    p.renpy.open_url = p.ns['_vnf_wrap_browser_opener'](opened.append)
    def callback(target):
        p.called.append(target)
        p.renpy.open_url('https://example.invalid/opaque')
    p.widget.style.hyperlink_functions = (None, callback, None)
    row = p.rows()[0]
    with pytest.raises(p.ns['_VNFExternalLinkReturned']) as returned:
        p.ns['_vnf_run_agent_action'](row['_action_obj'])
    assert p.called == ['glossary:nova'] and opened == []
    assert returned.value.result['outcome_unconfirmed']
    p.widget.tokens = [(TEXT, 'Literal {a=glossary}Nova{/a} [name]')]
    p.ns['_vnf_presented_say'] = lambda: {'text': '{{a=glossary}Nova{{/a}', 'widget': p.widget}
    assert not p.rows() and not p.ns['_vnf_dialogue_links_waiting']()


def test_periodic_link_observation_failure_stays_inside_engine_boundary():
    p = environment()
    exec_shim_nodes(shim_nodes('_vnf_periodic_auto_advance'), p.ns)
    p.ns['vnf_player'].auto_advance = True
    p.runtime._vnf_auto_advance_active = True
    continued = []
    def broken(): raise ValueError('owned link observer failure')
    p.ns['_vnf_dialogue_links_waiting'] = broken
    p.ns['_vnf_interaction_owner'] = lambda: continued.append(True) or {'menu': True}
    p.ns['_vnf_periodic_auto_advance']()
    assert continued == [True]


def test_public_strict_binding_refuses_opaque_callback_after_publication():
    import uuid
    from test_native_focus_actions import focus_setup
    from vnflight.format import build_state_data, format_state_text
    p = focus_setup()
    ns, renpy = p.ns, p.ns['renpy']
    widget = Text()
    widget.tokens = [(TAG, 'a=glossary:nova'), (TEXT, 'Owned glossary'), (TAG, '/a')]
    widget.layout = NS(hyperlink_targets={1: 'glossary:nova'})
    class Callback:
        effect = 'original'
        def __call__(self, target): p.effects.append(self.effect)
    callback = Callback()
    widget.style = NS(hyperlink_functions=(None, callback, None), slow_abortable=True)
    renpy.text.text = NS(Text=Text)
    renpy.text.textsupport = NS(TEXT=TEXT, TAG=TAG, PARAGRAPH=PARAGRAPH)
    renpy.display.focus.focus_list = [NS(widget=widget, arg=1, screen=p.owner, x=20, y=30, w=90, h=25)]
    renpy.display.render = NS(screen_render=NS(focus_at_point=lambda x, y, owner: (widget, 1, p.owner)))
    ns['_vnf_uuid_module'] = uuid
    ns['vnf_player'].external_links = 'return'
    rows = ns['_vnf_hyperlink_rows'](ns['_vnf_screen_input_snapshot']())
    ns['_vnf_push_game_state'](dict(texts=['Owned glossary'], choices=[], value_map={}, buttons=rows),
        [], [], inventory_stats=([], {}, p.e.p.env['now']))
    public = format_state_text(build_state_data(p.e.p.bridge.get_state()), fmt='json')
    decision = next(row for row in public['_decision_interactions'] if row['display_label'] == 'Owned glossary')
    assert decision['binding_support'] == 'identity_only'
    ns['_vnf_cmd_act']('act', dict(id=decision['id'], nonce='target-hover'))
    callback.effect = 'replacement'
    ns['vnf_player'].strict_action_bindings = True
    ns['_vnf_execute_native_action_once']()
    assert p.effects == []
    receipt, = p.ending()
    assert receipt['success'] is False and receipt['reason'] == 'binding_unproven'
