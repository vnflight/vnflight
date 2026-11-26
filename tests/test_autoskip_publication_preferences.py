"""Reversible playback preference ownership through production entry points."""
from types import SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st

from test_preference_ledger import preference_session
from test_shim_static import load_shim_functions


@pytest.mark.parametrize('route', ['setting', 'command'])
def test_fast_forward_round_trip_restores_only_its_own_changes(route):
    ns, prefs, persistent = preference_session()
    before = vars(prefs).copy()
    if route == 'setting':
        toggle = lambda value: ns['_vnf_set_config_key']('fast_forward', value)
    else:
        ns['_vnf_client'] = NS(push_event=lambda event: None)
        ns = load_shim_functions('_vnf_cmd_fast_forward_on', '_vnf_cmd_fast_forward_off', namespace=ns)
        toggle = lambda value: ns['_vnf_cmd_fast_forward_' + ('on' if value else 'off')]('', {})
    toggle(True)
    assert ns['vnf_player'].auto_advance
    toggle(False)
    assert not ns['vnf_player'].auto_advance
    assert not ns['_vnf_runtime']._vnf_auto_advance_active
    assert vars(prefs) == before
    assert not ns['_vnf_runtime'].preference_claims
    assert not persistent._vnf_stashed_prefs


@pytest.mark.parametrize('mode', ['text', 'external'])
@pytest.mark.parametrize('feature', ['auto_advance', 'fast_forward'])
def test_non_afm_auto_advance_does_not_own_player_slider(mode, feature):
    ns, prefs, persistent = preference_session()
    prefs.afm_time = 23
    ns['vnf_player'].dialogue_advance_mode = mode
    ns['_vnf_set_config_key'](feature, True)
    assert prefs.afm_enable is False
    assert prefs.afm_time == 23
    assert 'afm_time' not in ns['_vnf_runtime'].preference_claims
    assert 'afm_time' not in persistent._vnf_stashed_prefs


@pytest.mark.parametrize('prior_auto', [False, True])
@pytest.mark.parametrize('explicit', [None, False, True])
def test_fast_forward_retains_independent_auto_advance_intent(prior_auto, explicit):
    ns, _, _ = preference_session()
    set_key = ns['_vnf_set_config_key']
    set_key('auto_advance', prior_auto)
    set_key('fast_forward', True)
    if explicit is not None:
        set_key('auto_advance', explicit)  # true may be the existing value
    set_key('fast_forward', False)
    expected = prior_auto if explicit is None else explicit
    assert ns['vnf_player'].auto_advance is expected
    assert ns['_vnf_runtime']._vnf_auto_advance_active is expected


@pytest.mark.parametrize('edited', [0, 0.25, 3])
def test_fast_forward_preserves_later_pacing_and_player_preference_edits(edited):
    ns, prefs, _ = preference_session()
    set_key = ns['_vnf_set_config_key']
    set_key('fast_forward', True)
    set_key('auto_advance_delay', edited)
    ns['vnf_player'].post_action_delay = 0.75
    ns['renpy'].config.allow_skipping = False
    prefs.text_cps, prefs.afm_time, prefs.afm_enable = 57, 27, False
    set_key('fast_forward', False)
    assert (prefs.text_cps, prefs.afm_time, prefs.afm_enable) == (57, 27, False)
    assert ns['vnf_player'].auto_advance_delay == edited
    assert ns['vnf_player'].post_action_delay == 0.75
    assert ns['renpy'].config.allow_skipping is False


def test_repeated_command_does_not_reacquire_edited_pacing_or_auto_intent():
    ns, prefs, _ = preference_session()
    ns['_vnf_client'] = NS(push_event=lambda event: None)
    ns = load_shim_functions('_vnf_cmd_fast_forward_on', '_vnf_cmd_fast_forward_off',
                             '_vnf_cmd_auto_advance_on', namespace=ns)
    ns['_vnf_cmd_fast_forward_on']('', {})
    ns['_vnf_set_config_key']('post_action_delay', 0.75)
    ns['_vnf_cmd_auto_advance_on']('', {})  # same-value explicit takeover
    prefs.text_cps = 53
    ns['_vnf_cmd_fast_forward_on']('', {})
    assert ns['vnf_player'].post_action_delay == 0.75 and prefs.text_cps == 53
    ns['_vnf_cmd_fast_forward_off']('', {})
    assert ns['vnf_player'].auto_advance is True
    assert ns['vnf_player'].post_action_delay == 0.75 and prefs.text_cps == 53


def test_load_start_reconciliation_does_not_turn_borrowed_auto_into_user_intent():
    ns, _, _ = preference_session()
    ns['_vnf_set_config_key']('fast_forward', True)
    ns['_vnf_runtime']._vnf_auto_advance_active = False
    ns['_vnf_enable_auto_advance']()  # same production call used by load/start
    ns['_vnf_set_config_key']('fast_forward', False)
    assert ns['vnf_player'].auto_advance is False
    assert ns['_vnf_runtime']._vnf_auto_advance_active is False


def test_mode_switch_releases_only_playback_slider_claims():
    ns, prefs, _ = preference_session()
    ns['_vnf_pref_claim']('other', 'afm_time', 29, 5)
    ns['_vnf_set_config_key']('fast_forward', True)
    assert prefs.afm_time == 1
    ns['_vnf_set_config_key']('dialogue_advance_mode', 'text')
    assert prefs.afm_time == 29
    assert ns['_vnf_runtime'].preference_claims['afm_time'] == {'other': (5, 29)}
    ns['_vnf_set_config_key']('dialogue_advance_mode', 'afm')
    assert prefs.afm_time == 1
    prefs.afm_time = 33
    ns['_vnf_set_config_key']('dialogue_advance_mode', 'external')
    assert prefs.afm_time == 33
    ns['_vnf_set_config_key']('fast_forward', False)
    ns['_vnf_pref_release']('other')
    assert prefs.afm_time == 33


@settings(max_examples=45, deadline=None)
@given(st.lists(st.sampled_from(['ff_on', 'ff_off', 'auto_on', 'auto_off',
                               'afm', 'text', 'external']), min_size=1, max_size=35))
def test_preference_intent_matches_independent_operation_model(operations):
    ns, prefs, _ = preference_session()
    ff, auto, borrowed, mode = False, False, False, 'afm'
    for op in operations:
        if op == 'ff_on':
            if not ff:
                borrowed = not auto
                auto = True
            ff = True
            ns['_vnf_set_config_key']('fast_forward', True)
        elif op == 'ff_off':
            if ff and borrowed:
                auto = False
            ff, borrowed = False, False
            ns['_vnf_set_config_key']('fast_forward', False)
        elif op.startswith('auto_'):
            auto, borrowed = op == 'auto_on', False
            ns['_vnf_set_config_key']('auto_advance', auto)
        else:
            mode = op
            ns['_vnf_set_config_key']('dialogue_advance_mode', mode)
        assert ns['vnf_player'].auto_advance is auto
        assert ns['_vnf_runtime']._vnf_auto_advance_active is auto
        assert prefs.afm_time == (1 if ff and mode == 'afm' else 6 if auto and mode == 'afm' else 15)
        slider_owners = set(ns['_vnf_runtime'].preference_claims.get('afm_time', {}))
        assert slider_owners == ({'fast_forward'} if ff and mode == 'afm' else set()) | (
            {'auto_advance'} if auto and mode == 'afm' else set())
