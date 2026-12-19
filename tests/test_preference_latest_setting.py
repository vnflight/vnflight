"""The latest intentional setting wins, the player's or the agent's.

Temporary claims (rewind hold, fast-forward, turbo) sit over it and give it
back on release; they never decide which intentional setting is latest.
"""
import pytest
from test_preference_ledger import preference_session


def test_rewind_hold_over_a_player_enabled_afm_gives_it_back():
    ns, prefs, persistent = preference_session()
    ns['_vnf_pref_claim']('auto_advance', 'afm_enable', False, 20)
    prefs.afm_enable = True  # the human turns auto-forward on in the game menu
    ns['_vnf_pref_claim']('rewind_hold', 'afm_enable', False, 40)
    assert prefs.afm_enable is False
    # Periodic sync while held keeps the hold and the held edit.
    ns['_vnf_pref_claim']('auto_advance', 'afm_enable', False, 20)
    assert prefs.afm_enable is False
    ns['_vnf_pref_release']('rewind_hold')
    assert prefs.afm_enable is True
    ns['_vnf_pref_claim']('auto_advance', 'afm_enable', False, 20)
    assert prefs.afm_enable is True


def test_fast_forward_over_a_player_speed_gives_it_back():
    ns, prefs, persistent = preference_session()
    ns['_vnf_pref_claim']('auto_advance', 'afm_time', 7, 20)
    prefs.afm_time = 25
    ns['_vnf_pref_claim']('fast_forward', 'afm_time', 1, 30)
    assert prefs.afm_time == 1
    ns['_vnf_pref_release']('fast_forward', 'afm_time')
    assert prefs.afm_time == 25
    ns['_vnf_pref_restore_all']()
    assert prefs.afm_time == 25 and not persistent._vnf_stashed_prefs


def test_explicit_agent_setting_after_the_edit_is_the_one_kept():
    ns, prefs, persistent = preference_session()
    ns['_vnf_pref_claim']('auto_advance', 'afm_enable', True, 20)
    prefs.afm_enable = False  # the human pauses auto-forward
    ns['_vnf_pref_claim']('auto_advance', 'afm_enable', True, 20, reassert=True)
    assert prefs.afm_enable is True  # then the agent turns it back on
    ns['_vnf_pref_claim']('rewind_hold', 'afm_enable', False, 40)
    ns['_vnf_pref_release']('rewind_hold')
    assert prefs.afm_enable is True


def test_agent_setting_changed_after_the_edit_survives_a_temporary_claim():
    ns, prefs, persistent = preference_session()
    ns['_vnf_pref_claim']('text_speed', 'text_cps', 45, 10)
    prefs.text_cps = 60
    ns['_vnf_pref_claim']('text_speed', 'text_cps', 50, 10)  # agent sets a new speed
    assert prefs.text_cps == 50
    ns['_vnf_pref_claim']('fast_forward', 'text_cps', 0, 30)
    ns['_vnf_pref_release']('fast_forward')
    assert prefs.text_cps == 50


@pytest.mark.parametrize('order', [('turbo', 'fast_forward'), ('fast_forward', 'turbo')])
def test_stacked_temporary_claims_give_the_edit_back_only_when_both_end(order):
    ns, prefs, persistent = preference_session()
    ns['_vnf_pref_claim']('text_speed', 'text_cps', 45, 10)
    prefs.text_cps = 60
    ns['_vnf_pref_claim']('fast_forward', 'text_cps', 5, 30)
    ns['_vnf_pref_claim']('turbo', 'text_cps', 0, 40)
    assert prefs.text_cps == 0
    ns['_vnf_pref_release'](order[0])
    assert prefs.text_cps == (5 if order[0] == 'turbo' else 0)
    ns['_vnf_pref_release'](order[1])
    assert prefs.text_cps == 60


def test_an_edit_during_the_hold_is_the_one_given_back():
    ns, prefs, persistent = preference_session()
    ns['_vnf_pref_claim']('auto_advance', 'afm_time', 7, 20)
    prefs.afm_time = 25
    ns['_vnf_pref_claim']('fast_forward', 'afm_time', 1, 30)
    prefs.afm_time = 12  # the human changes it again mid fast-forward
    ns['_vnf_pref_release']('fast_forward', 'afm_time')
    assert prefs.afm_time == 12


def test_agent_setting_made_during_a_temporary_claim_is_the_one_kept():
    ns, prefs, persistent = preference_session()
    ns['_vnf_set_config_key']('text_cps', 45)
    prefs.text_cps = 60
    ns['_vnf_pref_claim']('fast_forward', 'text_cps', 0, 30)
    ns['_vnf_set_config_key']('text_cps', 50)  # the agent, while fast-forward runs
    assert prefs.text_cps == 0
    ns['_vnf_pref_release']('fast_forward')
    assert prefs.text_cps == 50


def test_explicitly_choosing_the_same_agent_value_again_is_deliberate():
    ns, prefs, persistent = preference_session()
    ns['_vnf_set_config_key']('text_cps', 45)
    prefs.text_cps = 60
    ns['_vnf_pref_claim']('fast_forward', 'text_cps', 0, 30)
    ns['_vnf_set_config_key']('text_cps', 45)
    ns['_vnf_pref_release']('fast_forward')
    assert prefs.text_cps == 45


@pytest.mark.parametrize('start', [('turbo', 'fast_forward'), ('fast_forward', 'turbo')])
@pytest.mark.parametrize('end', [('turbo', 'fast_forward'), ('fast_forward', 'turbo')])
def test_overlapping_temporary_claims_in_any_order(start, end):
    ns, prefs, persistent = preference_session()
    ns['_vnf_pref_claim']('text_speed', 'text_cps', 45, 10)
    prefs.text_cps = 60
    values = {'turbo': (0, 40), 'fast_forward': (5, 30)}
    for owner in start:
        ns['_vnf_pref_claim'](owner, 'text_cps', values[owner][0], values[owner][1])
    assert prefs.text_cps == 0
    ns['_vnf_pref_release'](end[0])
    assert prefs.text_cps == values[end[1]][0]
    ns['_vnf_pref_release'](end[1])
    assert prefs.text_cps == 60


def test_a_losing_claim_change_does_not_replace_a_newer_edit():
    ns, prefs, persistent = preference_session()
    ns['_vnf_pref_claim']('low', 'text_cps', 40, 10)
    ns['_vnf_pref_claim']('profile', 'text_cps', 45, 20)
    prefs.text_cps = 60
    ns['_vnf_pref_claim']('low', 'text_cps', 42, 10)
    assert prefs.text_cps == 60
