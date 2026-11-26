"""Native screen facts, actual scraper/publication and fresh execution policy."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from hypothesis import example, given, settings, strategies as st

from test_visible_action_scrape import Text
from test_autoskip_handover import Button, ChoiceReturn
from test_modal_reachability import engine, controls
from test_own_modal_choice_publication import install_scraper
from vnflight.format import build_state_data, format_state_text


@pytest.mark.parametrize('version_flag', [False, True])
@pytest.mark.parametrize('sensitivity', ['missing', True, False])
def test_feature_presence_not_engine_version_controls_sensitivity(version_flag, sensitivity):
    e = engine()
    root = e.add('panel')
    e.ns['_vnf_is_renpy6'] = version_flag
    if sensitivity == 'missing':
        del root.screen.sensitive
    else:
        root.screen.sensitive = sensitivity
    locator = e.ns['_vnf_button_locator'](root.child, 'panel')
    expected = sensitivity is not False
    assert bool(controls(e.publish())) is expected
    assert (e.ns['_vnf_live_button_action'](root.child.action, 'panel', locator) is root.child.action) is expected


@pytest.mark.parametrize('sensitivity', [True, False])
@pytest.mark.parametrize('wrapped', [False, True])
def test_callable_modal_preserves_full_observation_and_only_holds_lower_controls(sensitivity, wrapped):
    e = engine()
    scrape = install_scraper(e)
    lower = e.add('lower')
    modal = e.add('partial', modal=lambda *args: (_ for _ in ()).throw(AssertionError('must not evaluate modal')))
    modal.screen.sensitive = sensitivity
    if wrapped:
        e.layers['screens'][-1].displayable = NS(child=modal)
    upper = e.add('upper', layer='top')
    for root in (lower, modal, upper):
        root.children.append(Text('Text ' + root.tag))
    lower_locator = e.ns['_vnf_button_locator'](lower.child, 'lower')
    scrape()
    state = e.p.bridge.get_state()
    assert e.p.bridge.get_screen_response()['snapshot_texts'] == ['Text upper', 'Text partial', 'Text lower']
    labels = [r['display_label'] for r in state['game_state']['interactions']]
    assert labels == (['upper', 'partial'] if sensitivity else ['upper'])
    assert e.ns['_vnf_has_modal_overlay'](strict=True) == 'partial'
    assert e.ns['_vnf_has_modal_overlay'](input_screen='partial', strict=True) == (None if sensitivity else 'partial')
    assert e.ns['_vnf_live_button_action'](lower.child.action, 'lower', lower_locator) is None
    e.act('@top:upper:upper')
    assert e.calls == ['upper']


@pytest.mark.parametrize('modal', [False, True, 'callable'])
@pytest.mark.parametrize('sensitive', [False, True])
def test_adapter_information_survives_actual_scrape_without_click_authority(modal, sensitive):
    e = engine()
    scrape = install_scraper(e)
    root = e.add('worldmap', modal=(lambda *a: False) if modal == 'callable' else modal, label='Close')
    root.screen.sensitive = sensitive
    def annotate(rows):
        for data in rows:
            if data['_tag'] == 'worldmap':
                for label in ('[locked] Tower', '[too late today: woods]', '[route unavailable]', '[blocked: tunnel]'):
                    data['buttons'].append(dict(label=label, screen='worldmap', actions=[],
                        action_strs=[], is_disabled=True, _category='map', index=17))
        return rows
    e.ns['_vnf_screen_transforms'].append((60, annotate))
    scrape()
    state = e.p.bridge.get_state()
    rows = state['game_state']['interactions']
    info = [row for row in rows if row['display_label'].startswith('[')]
    assert len(info) == 4
    assert all(row['disabled'] and row['index'] is None for row in info)
    assert all(row['id'] not in e.ns['_vnf_runtime']._vnf_interaction_raw_refs for row in info)
    public = format_state_text(build_state_data(state), fmt='json')
    assert [row['label'] for row in public['controls']] == (['Close'] if sensitive else [])
    e.act(info[0]['id'])
    assert e.calls == []
    assert any(ev.get('command') == 'act' and ev.get('success') is False for ev in e.p.events)


@pytest.mark.parametrize('owner', ['unknown', 'ambiguous', 'covered', 'uncovered'])
def test_synthetic_information_requires_unambiguous_owner_when_modal_present(owner):
    e = engine()
    if owner in ('ambiguous', 'covered'):
        e.add('worldmap')
    e.add('cover', modal=True)
    if owner in ('ambiguous', 'uncovered'):
        e.add('worldmap', layer='top')
    action = dict(source='button', label='[locked] Tower', screen='worldmap', actions=[], index=20)
    rows = e.ns['_vnf_action_transform_modal_filter']([action], {})
    assert bool(rows) is (owner == 'uncovered')
    if rows:
        assert rows[0]['disabled'] and rows[0]['index'] is None
    assert 'disabled' not in action  # input was not rewritten


@pytest.mark.parametrize('names', [[], None, ['NullAction']])
def test_unknown_owner_information_without_modal_is_visible_but_not_actionable(names):
    e = engine()
    info = dict(source='button', label='[locked] Tower', screen='adapter-only', actions=names)
    fake_control = dict(source='button', label='Go', screen='adapter-only', actions=['Function'])
    rows = e.ns['_vnf_action_transform_modal_filter']([info, fake_control], {})
    assert len(rows) == 1 and rows[0]['disabled'] and rows[0]['label'] == info['label']


@pytest.mark.parametrize('cover', ['none', 'insensitive', 'callable'])
def test_owned_modal_autoskip_hint_matches_real_resolver_gate_without_extra_transform_walk(cover):
    e = engine()
    scrape = install_scraper(e)
    e.ns['vnf_player'].auto_skip_single_choice = True
    action = ChoiceReturn(10)
    action.label, action.location = 'Only way', e.p.contexts[-1].current
    def native(items):
        root = e.add('owned_choice', modal=True)
        root.children = [Button(label, value) for label, value in items]
        root.child = root.children[-1]
        if cover != 'none':
            blocker = e.add('cover', layer='overlay', modal=(lambda *a: False) if cover == 'callable' else True)
            blocker.screen.sensitive = cover != 'insensitive'
        state = e.ns['_vnf_autoskip']
        ready = e.ns['_vnf_autoskip_ready'](state.resolve_choices, state.resolve_value_map,
                                           menu_input=state.resolve_native_input)
        assert ready is (cover == 'none')
        scrape()
        game_state = e.p.bridge.get_state()['game_state']
        assert bool(game_state.get('_auto_advancing')) is ready
        # Calling only hint projection must never rerun adapter transforms.
        walks = len(e.p.walks)
        e.ns['_vnf_tag_autoskip_interaction'](e.ns['_vnf_runtime']._vnf_current_interactions, ['owned_choice'])
        assert len(e.p.walks) == walks
        return 10
    assert e.ns['_vnf_make_menu_wrapper'](native)([('Only way', action)]) == 10


# This subsumes test_modal_reachability's former fixed-modal ordering property.
# Keep its plain-screen domain and ten-row bound, and check execution as well as
# publication. Boundary examples pin the cuts that random examples may miss.
@settings(max_examples=40, deadline=None)
@example(rows=[(0, 'none', True)] * 10)
@example(rows=[(2, 'fixed', True), (0, 'none', True), (2, 'none', True)])
@example(rows=[(0, 'none', True), (1, 'fixed', False), (2, 'none', True)])
@example(rows=[(0, 'none', True), (1, 'callable', 'missing'), (2, 'none', True)])
@given(st.one_of(
    st.lists(st.tuples(st.integers(0, 2), st.sampled_from(['none', 'fixed']), st.just(True)),
             min_size=1, max_size=10),
    st.lists(st.tuples(st.integers(0, 2), st.sampled_from(['none', 'fixed', 'callable']),
                      st.sampled_from(['missing', True, False])), min_size=1, max_size=10)))
def test_generated_screen_facts_share_publication_and_execution_cut(rows):
    e = engine()
    ordered = []
    for i, (layer, modality, sensitivity) in enumerate(rows):
        root = e.add('row-%s' % i, layer=['screens', 'overlay', 'top'][layer],
                     modal=(lambda *args: False) if modality == 'callable' else modality == 'fixed')
        if sensitivity == 'missing':
            del root.screen.sensitive
        else:
            root.screen.sensitive = sensitivity
        locator = e.ns['_vnf_button_locator'](root.child, root.tag, root)
        ordered.append((layer, i, root, modality, sensitivity, locator))
    ordered.sort(key=lambda row: (row[0], row[1]), reverse=True)
    expected, blocked = [], False
    for _, _, root, modality, sensitivity, locator in ordered:
        permitted = not blocked and sensitivity is not False
        if permitted:
            expected.append(root.tag)
        assert (e.ns['_vnf_live_button_action'](root.child.action, root.tag, locator) is root.child.action) is permitted
        blocked = blocked or modality != 'none'
    assert [label for label, iid in controls(e.publish())] == expected


SDK_FOCUS = json.loads((Path(__file__).parent / 'fixtures/engine_screen_focus_modal.json').read_text())


@pytest.mark.parametrize('version', SDK_FOCUS)
@pytest.mark.parametrize('sensitive', [False, True])
@pytest.mark.parametrize('modality', ['none', 'fixed', 'callable'])
def test_exact_sdk_focus_method_does_not_gate_modal_mark_on_sensitivity(version, sensitive, modality):
    record = SDK_FOCUS[version]
    source = record['source']
    assert hashlib.sha256(source.encode()).hexdigest() == record['source_sha256']
    marks, visits = [], []
    ns = dict(OLD=4, HIDE=3, push_current_screen=lambda s: None, pop_current_screen=lambda: None,
        renpy=NS(display=NS(focus=NS(mark_modal=lambda: marks.append('barrier')))))
    exec(compile(source, record['path'], 'exec'), ns)
    root = NS(phase=1, screen=NS(sensitive=sensitive),
        modal=(lambda *args: True) if modality == 'callable' else modality == 'fixed',
        child=NS(find_focusable=lambda callback, name: visits.append(name)))
    ns['find_focusable'](root, None, 'current')
    assert visits == ['current']
    assert bool(marks) is (version != '6.99.12' and modality == 'fixed')
    if version == '6.99.12':
        # R6 has no focus-generation modal mark; its real event method imposes
        # the barrier after dispatching this screen's children instead.
        event = record['event']
        assert hashlib.sha256(event['source'].encode()).hexdigest() == event['source_sha256']
        class IgnoreLayers(Exception):
            pass
        ns['renpy'].display.layout = NS(IgnoreLayers=IgnoreLayers)
        root.child.event = lambda *args: None
        exec(compile(event['source'], record['path'], 'exec'), ns)
        if modality != 'none':
            with pytest.raises(IgnoreLayers):
                ns['event'](root, object(), 0, 0, 0)
        else:
            assert ns['event'](root, object(), 0, 0, 0) is None



def test_insensitive_modal_blocks_a_previously_queued_click_then_hidden_phase_recovers():
    e = engine()
    lower = e.add('lower')
    assert controls(e.publish()) == [('lower', 'lower:lower')]
    e.ns['_vnf_cmd_act']('act', dict(id='lower:lower', nonce='before-cover'))
    upper = e.add('cover', layer='overlay', modal=True)
    upper.screen.sensitive = False
    assert controls(e.publish()) == []
    assert e.ns['_vnf_has_modal_overlay'](strict=True) == 'cover'
    e.ns['_vnf_execute_native_action_once']()
    assert e.calls == []
    assert any(event.get('nonce') == 'before-cover' and event.get('success') is False
               for event in e.p.events)
    upper.phase = 3
    assert controls(e.publish()) == [('lower', 'lower:lower')]
    e.act('lower:lower')
    assert e.calls == ['lower']


@pytest.mark.parametrize('activated', [False, True])
def test_choice_verdicts_wait_for_the_activated_request(activated):
    """Planning a menu that is not yet current once matched the previous frame's buttons and disabled its first choice for
    good. Verdicts wait for the activated request's map."""
    e = engine()
    seen = []
    def verdict(value, snapshot, key):
        seen.append((value, key))
        return 'disabled'
    e.ns['_vnf_menu_pointer_verdict'] = verdict
    e.ns['_vnf_request'].value_map = {1: 'shut'} if activated else None
    row = dict(source='choice', label='Locked door', choice_value_index=1, index=1)
    rows = e.ns['_vnf_action_transform_modal_filter'](
        [row], {'_choice_menu': {'value_map': {1: 'shut'}}})
    assert len(rows) == 1
    if activated:
        assert seen == [('shut', 1)] and rows[0]['disabled'] and rows[0]['index'] is None
    else:
        assert seen == [] and not rows[0].get('disabled') and rows[0]['index'] == 1
