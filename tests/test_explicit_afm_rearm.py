"""Explicit resume differs from periodic reconciliation after native AFM stops."""
import pytest

from test_preference_ledger import preference_session


@pytest.mark.parametrize('original', [False, True])
@pytest.mark.parametrize('entry', ['command', 'setting'])
def test_explicit_rearm_resumes_afm_and_retains_external_values_for_release(original, entry):
    ns, prefs, persistent = preference_session()
    prefs.afm_enable = original
    ns['_vnf_enable_auto_advance'](explicit=True)
    assert prefs.afm_enable is True
    # A game's reader or a player turns native AFM off and changes reading speed.
    prefs.afm_enable, prefs.afm_time = False, 77
    ns['_vnf_pref_sync_auto_advance']()
    ns['_vnf_enable_auto_advance']()  # Load/start reconciliation is not a command.
    assert prefs.afm_enable is False and prefs.afm_time == 77
    assert persistent._vnf_applied_prefs['afm_enable']['player_override'] is True
    if entry == 'command':
        ns['_vnf_enable_auto_advance'](explicit=True)
    else:
        ns['_vnf_set_config_key']('auto_advance', True)
    assert prefs.afm_enable is True
    assert prefs.afm_time == 77  # Resume does not replace the player's speed.
    assert persistent._vnf_stashed_prefs['afm_enable'] is False
    assert persistent._vnf_applied_prefs['afm_enable']['player_override'] is False
    ns['_vnf_pref_sync_auto_advance']()
    assert prefs.afm_enable is True
    ns['_vnf_disable_auto_advance'](explicit=True)
    assert prefs.afm_enable is False and prefs.afm_time == 77


def test_external_override_after_explicit_rearm_still_wins():
    ns, prefs, persistent = preference_session()
    ns['_vnf_enable_auto_advance'](explicit=True)
    prefs.afm_enable = False
    ns['_vnf_enable_auto_advance'](explicit=True)
    assert prefs.afm_enable is True
    prefs.afm_enable = False
    ns['_vnf_pref_sync_auto_advance']()
    assert prefs.afm_enable is False
    ns['_vnf_pref_restore_all']()
    assert prefs.afm_enable is False and persistent._vnf_stashed_prefs is None


def test_repeated_resume_does_not_capture_our_own_enabled_value_as_original():
    ns, prefs, _ = preference_session()
    for _ in range(3):
        ns['_vnf_enable_auto_advance'](explicit=True)
    ns['_vnf_disable_auto_advance'](explicit=True)
    assert prefs.afm_enable is False


@pytest.mark.parametrize('mode', ['afm', 'text', 'external'])
def test_only_explicit_native_afm_off_to_on_wakes_current_interaction(mode):
    ns, prefs, _ = preference_session()
    ns['vnf_player'].dialogue_advance_mode = mode
    restarts = []
    ns['renpy'].restart_interaction = lambda: restarts.append(True)
    ns['_vnf_enable_auto_advance'](explicit=True)
    assert len(restarts) == (1 if mode == 'afm' else 0)
    ns['_vnf_enable_auto_advance'](explicit=True)
    ns['_vnf_pref_sync_auto_advance']()
    assert len(restarts) == (1 if mode == 'afm' else 0)
    prefs.afm_enable = False
    ns['_vnf_enable_auto_advance']()
    assert len(restarts) == (1 if mode == 'afm' else 0)
    ns['_vnf_enable_auto_advance'](explicit=True)
    assert len(restarts) == (2 if mode == 'afm' else 0)
