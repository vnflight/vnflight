"""Shared native owner cut through input delivery, scraper and live acts."""
from types import SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st

from test_legacy_input_event import fixture, native_screens, NativeScreen, Ignore
from test_shim_static import load_shim_functions
from test_modal_reachability import engine, controls
from test_own_modal_choice_publication import install_scraper
from test_visible_action_scrape import Text


@pytest.mark.parametrize('background_kind', ['sensitive', 'insensitive', 'callable'])
@pytest.mark.parametrize('input_modal', [False, True])
def test_actual_input_delivery_ignores_only_modal_below_its_owner(background_kind, input_modal):
    ns, request, widget, events, calls, _, End = fixture(synthetic=False)
    background = NativeScreen(modal=(lambda *a: True) if background_kind == 'callable' else True,
        screen=NS(sensitive=background_kind != 'insensitive'), scope={})
    own = NativeScreen(modal=input_modal)
    screens = [('background', background), ('name_input', own), ('foreign', NativeScreen(modal=True))]
    native_screens(ns['renpy'], screens)
    ns['renpy'].python = NS(py_eval=lambda expression, **kw: expression)
    ns['renpy'].exports.get_screen = lambda name, layer=None: dict(screens).get(name)
    request.input_delivery['screen'] = 'name_input'
    request.poll_scope.input_screen_owner = own
    ns['_vnf_has_modal_overlay'] = load_shim_functions('_vnf_has_modal_overlay',
        namespace={'renpy': ns['renpy']})['_vnf_has_modal_overlay']
    event = NS(_vnf_input_nonce='once', _vnf_request_token=request.poll_token)
    with pytest.raises(Ignore):
        ns['_vnf_6x_input_event'](widget, event, 0, 0, 0)
    assert events[-1]['modal'] == 'foreign'
    assert not calls and not request.input_delivery.get('submitted')
    screens.pop()
    with pytest.raises(End, match='Alex'):
        ns['_vnf_6x_input_event'](widget, event, 0, 0, 0)
    assert calls == ['Alex']
    assert request.input_delivery['submitted'] is True
    assert request.request_id == 'name'  # native wrapper still owns the receipt


@pytest.mark.parametrize('fact', ['missing_modal', 'none_definition'])
def test_partial_screen_fact_is_local_in_complete_scrape(fact):
    e = engine()
    scrape = install_scraper(e)
    lower = e.add('lower')
    partial = e.add('partial', modal=True)
    upper = e.add('upper', layer='top')
    for root in (lower, partial, upper):
        root.children.append(Text('Text ' + root.tag))
    if fact == 'missing_modal':
        del partial.modal
    else:
        partial.screen = None
    scrape()
    assert e.p.bridge.get_screen_response()['snapshot_texts'] == ['Text upper', 'Text partial', 'Text lower']
    rows = e.p.bridge.get_state()['game_state']['interactions']
    assert [r['display_label'] for r in rows] == (['upper', 'partial'] if fact == 'missing_modal' else ['upper'])
    lower_locator = e.ns['_vnf_button_locator'](lower.child, 'lower', lower)
    assert e.ns['_vnf_live_button_action'](lower.child.action, 'lower', lower_locator) is None
    assert e.ns['_vnf_has_modal_overlay'](strict=True) == 'partial'
    e.act('@top:upper:upper')
    assert e.calls == ['upper']
    if fact == 'missing_modal':
        partial.modal = False
    else:
        partial.screen = NS(sensitive=True)
        partial.modal = False
    scrape()
    assert [r['display_label'] for r in e.p.bridge.get_state()['game_state']['interactions']] == ['upper', 'partial', 'lower']


@pytest.mark.parametrize('covered', [False, True])
@pytest.mark.parametrize('adapter_disabled', [False, True])
def test_disabled_native_information_keeps_exact_owner_but_never_act_authority(covered, adapter_disabled):
    e = engine()
    root = e.add('same', label='Unavailable')
    root.screen.sensitive = False
    root.child.sensitive = adapter_disabled
    if adapter_disabled:
        def disable(actions, context):
            for action in actions:
                if action.get('_displayable') is root.child:
                    action['disabled'] = True
            return actions
        e.ns['_vnf_action_transforms'].insert(0, (5, disable))
    # A same-tag screen on another layer cannot substitute for this locator.
    e.add('same', layer='top', label='Upper', modal=covered)
    public = e.publish(rename='adapter-name')
    rows = e.p.bridge.get_state()['game_state']['interactions']
    info = [r for r in rows if r['display_label'] == 'Unavailable']
    assert bool(info) is (not covered)
    if info:
        assert info[0]['disabled'] and info[0]['index'] is None
        e.act(info[0]['id'])
        assert e.calls == []
    assert [label for label, iid in controls(public)] == ['Upper']
    assert [r['index'] for r in rows if not r['disabled']] == [1]
    locator = e.ns['_vnf_button_locator'](root.child, 'same', root)
    assert e.ns['_vnf_live_button_action'](root.child.action, 'same', locator) is None


def test_input_owner_missing_insensitive_and_generic_menu_blockers():
    e = engine()
    own = e.add('input')
    helper = e.ns['_vnf_has_modal_overlay']
    assert helper(input_screen='absent', strict=True) == '<input screen unavailable>'
    own.screen.sensitive = False
    assert helper(input_screen='input', strict=True) == 'input'
    own.screen.sensitive = True
    menu = e.add('menu', modal=False)
    e.ns['_vnf_is_generic_game_menu_showing'] = lambda: True
    assert helper(input_screen='input', strict=True) == 'menu'
    # The same contextual sentinel underneath cannot block this owner.
    e.layers['screens'].reverse()
    assert helper(input_screen='input', strict=True) is None
    # A stale get_screen result outside the native snapshot grants no input.
    e.layers['screens'][:] = [entry for entry in e.layers['screens'] if entry.displayable is menu]
    e.ns['renpy'].exports.get_screen = lambda name: own
    e.ns['_vnf_is_generic_game_menu_showing'] = lambda: False
    assert helper(input_screen='input', strict=True) == '<native screen unavailable>'


@settings(max_examples=35, deadline=None)
@given(st.lists(st.tuples(st.booleans(), st.sampled_from(['missing', 'none', 'yes', 'no'])), min_size=1, max_size=7), st.data())
def test_shared_owner_lookup_matches_native_order_for_input_display_and_execution(facts, data):
    e = engine()
    roots = []
    for i, (modal, sensitivity) in enumerate(facts):
        root = e.add('screen' + str(i), modal=modal)
        if sensitivity == 'missing':
            root.screen = NS()
        elif sensitivity == 'none':
            root.screen = None
        else:
            root.screen.sensitive = sensitivity == 'yes'
        roots.append(root)
    selected = data.draw(st.integers(min_value=0, max_value=len(roots)-1))
    above = [i for i in range(len(roots)-1, selected, -1) if facts[i][0]]
    sensitive = facts[selected][1] in ('missing', 'yes')
    expected = roots[above[0]].tag if above else (None if sensitive else roots[selected].tag)
    snapshot = e.ns['_vnf_screen_input_snapshot']()
    locator = e.ns['_vnf_button_locator'](roots[selected].child, roots[selected].tag, roots[selected], input_snapshot=snapshot)
    assert e.ns['_vnf_has_modal_overlay'](input_screen=roots[selected].tag, strict=True) == expected
    assert e.ns['_vnf_locator_reachable'](locator, snapshot) is (expected is None)
    assert e.ns['_vnf_locator_reachable'](locator, snapshot, require_sensitive=False) is (not above)
