"""Player edits, disabled feature intent, and actual roll-forward timing."""
from types import SimpleNamespace as NS
import pytest
from test_preference_ledger import preference_session
from test_shim_static import load_shim_functions
from test_end_to_end_regressions import _executor


@pytest.mark.parametrize('refresh_first', [False, True])
@pytest.mark.parametrize('kill', [False, True])
def test_temporary_feature_over_an_edit_gives_the_edit_back(refresh_first, kill):
    ns, prefs, persistent = preference_session()
    ns['_vnf_pref_claim']('text_speed', 'text_cps', 45, 10)
    prefs.text_cps = 60
    if refresh_first:
        ns['_vnf_pref_claim']('text_speed', 'text_cps', 45, 10)
        assert prefs.text_cps == 60
    ns['_vnf_enable_fast_forward']()
    assert prefs.text_cps == 0
    if kill:
        ns, _, _ = preference_session(prefs, persistent)
        ns['_vnf_reconcile_stashed_prefs']()
    else:
        ns['_vnf_disable_fast_forward']()
        # The player's edit is newer than the older claim: it comes back.
        assert prefs.text_cps == 60
        ns['_vnf_pref_restore_all']()
    assert prefs.text_cps == 60
    assert not persistent._vnf_stashed_prefs


@pytest.mark.parametrize('refresh', [False, True])
@pytest.mark.parametrize('finish', ['release', 'disable', 'quit', 'kill'])
def test_external_edits_never_replace_the_original(refresh, finish):
    ns, prefs, persistent = preference_session()
    ns['renpy'].persistent = NS(update=lambda *a: None)
    ns['_vnf_set_config_key']('allow_user_override', False)
    ns['_vnf_pref_claim']('turbo', 'text_cps', 0, 40)
    prefs.text_cps = 60
    if refresh:
        ns['_vnf_pref_claim']('turbo', 'text_cps', 0, 40)
        assert prefs.text_cps == 0
    if finish == 'release':
        ns['_vnf_pref_release']('turbo')
        ns['_vnf_pref_restore_all']()
    elif finish == 'disable':
        ns['_vnf_set_config_key']('enabled', False, remote=False)
    elif finish == 'quit':
        ns['_vnf_pref_shutdown']()
    else:
        # The next startup defaults to interactive; recovery must use the
        # departed session's persisted policy, not this new setting.
        ns, _, _ = preference_session(prefs, persistent)
        ns['_vnf_reconcile_stashed_prefs']()
    assert prefs.text_cps == 30
    assert not persistent._vnf_stashed_prefs


def test_switching_external_to_interactive_does_not_adopt_external_edit():
    ns, prefs, persistent = preference_session()
    ns['_vnf_set_config_key']('allow_user_override', False)
    ns['_vnf_pref_claim']('turbo', 'text_cps', 0, 40)
    prefs.text_cps = 60
    ns['_vnf_set_config_key']('allow_user_override', True)
    assert prefs.text_cps == 0
    ns['_vnf_pref_restore_all']()
    assert prefs.text_cps == 30


def test_switching_to_external_keeps_an_already_accepted_interactive_edit():
    ns, prefs, persistent = preference_session()
    ns['_vnf_pref_claim']('turbo', 'text_cps', 0, 40)
    prefs.text_cps = 60
    ns['_vnf_set_config_key']('allow_user_override', False)
    assert prefs.text_cps == 0
    prefs.text_cps = 75
    ns['_vnf_pref_restore_all']()
    assert prefs.text_cps == 60


@pytest.mark.parametrize('finish', ['release', 'disable', 'quit', 'kill'])
@pytest.mark.parametrize('refresh', [False, True])
def test_player_edit_survives_overlapping_claims_and_restart(finish, refresh):
    ns, prefs, persistent = preference_session()
    ns['renpy'].persistent = NS(update=lambda *a: None)
    ns['_vnf_pref_claim']('text_speed', 'text_cps', 45, 10)
    ns['_vnf_pref_claim']('turbo', 'text_cps', 0, 40)
    prefs.text_cps = 60
    if refresh:
        ns['_vnf_pref_claim']('turbo', 'text_cps', 0, 40)
        assert prefs.text_cps == 60
    if finish == 'release':
        ns['_vnf_pref_release']('turbo')
        assert prefs.text_cps == 60
        ns['_vnf_pref_claim']('text_speed', 'text_cps', 45, 10)
        assert prefs.text_cps == 60
        ns['_vnf_pref_release']('text_speed')
    elif finish == 'disable':
        ns['_vnf_set_config_key']('enabled', False, remote=False)
    elif finish == 'quit':
        ns['_vnf_pref_shutdown']()
    restarted, _, _ = preference_session(prefs, persistent)
    restarted['_vnf_reconcile_stashed_prefs']()
    assert prefs.text_cps == 60
    assert not persistent._vnf_stashed_prefs
    assert not persistent._vnf_applied_prefs


@pytest.mark.parametrize('restart', [False, True])
def test_player_changes_again_to_the_old_shim_value(restart):
    ns, prefs, persistent = preference_session()
    ns['_vnf_pref_claim']('turbo', 'text_cps', 0, 40)
    prefs.text_cps = 60
    ns['_vnf_pref_claim']('turbo', 'text_cps', 0, 40)
    prefs.text_cps = 0
    if restart:
        ns, _, _ = preference_session(prefs, persistent)
    ns['_vnf_pref_restore_all']()
    assert prefs.text_cps == 0


def test_disable_reenable_reapplies_fast_forward_without_overwriting_original():
    ns, prefs, persistent = preference_session()
    ns['_vnf_set_config_key']('fast_forward', True)
    assert prefs.text_cps == 0 and prefs.afm_time == 1
    ns['_vnf_set_config_key']('enabled', False, remote=False)
    assert ns['vnf_player'].fast_forward is True
    assert prefs.text_cps == 30 and prefs.afm_time == 15
    ns['_vnf_set_config_key']('enabled', True, remote=False)
    assert prefs.text_cps == 0 and prefs.afm_time == 1
    ns['_vnf_set_config_key']('enabled', False, remote=False)
    assert prefs.text_cps == 30 and prefs.afm_time == 15


@pytest.mark.parametrize('returns', [True, None])
def test_replay_executor_intent_survives_engine_begin_then_is_consumed(returns):
    events, resumed = [], []
    ns = _executor(lambda action: returns, 'replay', events)
    ns['_vnf_runtime'].native_command_pending['kind'] = 'rollforward'
    ns['renpy'].end_interaction = lambda value: None
    ns['_vnf_execute_native_action_once']()
    ns['renpy'].game.after_rollback = returns is not None
    ns['renpy'].game.log = NS(rolled_forward=False)
    ns.update(_vnf_is_renpy6=False, _vnf_rollback_resume_seen=[False],
              _vnf_sys_mod=NS(_vnf_rollback_pending=[False]),
              _vnf_finish_rollback_resume=lambda: resumed.append(True))
    ns = load_shim_functions('_vnf_observe_rollback_resume', namespace=ns)
    ns['_vnf_observe_rollback_resume']()
    ns['_vnf_observe_rollback_resume']()
    assert resumed == []
    assert not ns['_vnf_runtime'].rollforward_resume_pending
    ns['renpy'].game.after_rollback = False
    ns['_vnf_observe_rollback_resume']()
    ns['renpy'].game.after_rollback = True
    ns['_vnf_runtime'].rollback_serial = 1  # A later accepted native rollback.
    ns['_vnf_observe_rollback_resume']()
    ns['_vnf_observe_rollback_resume']()
    assert resumed == [True]


@pytest.mark.parametrize("kill", [False, True])
def test_changed_active_claim_overrides_edit_and_restores_it(kill):
    ns, prefs, persistent = preference_session()
    ns['_vnf_pref_claim']('text_speed', 'text_cps', 45, 10)
    prefs.text_cps = 60
    ns['_vnf_pref_claim']('text_speed', 'text_cps', 45, 10)
    assert prefs.text_cps == 60
    ns['_vnf_pref_claim']('text_speed', 'text_cps', 75, 10)
    assert prefs.text_cps == 75
    if kill:
        ns, _, _ = preference_session(prefs, persistent)
        ns['_vnf_reconcile_stashed_prefs']()
    else:
        ns['_vnf_pref_release']('text_speed')
    assert prefs.text_cps == 60
