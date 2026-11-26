"""Player values survive profiles, overlapping features and a process restart."""
import json
import ast
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions, parse_shim_python


def preference_session(prefs=None, persistent=None):
    prefs = prefs or NS(text_cps=30, afm_time=15, afm_enable=False, transitions=2)
    persistent = persistent or NS(_vnf_stashed_prefs=None)
    player = NS(enabled=True, auto_advance_delay=2., post_action_delay=.5,
                fast_forward=False, auto_advance=False, turbo=False, reading_cps=40,
                text_cps=0, dialogue_advance_mode='auto', allow_user_override=True,
                move_host_pointer=False, post_reveal_hold=0.,
                choice_delay_offset_no_scroll=0, choice_delay_speed_no_scroll=0,
                click_delay_offset=0, click_delay_speed=0, pre_resolve_step_delay=0,
                scrape_screens_delay=0, auto_advance_on_start=False)
    names = ['_vnf_apply_text_cps_preference',
             '_vnf_effective_dialogue_advance_mode', '_vnf_refresh_dialogue_advance_preferences',
             '_vnf_set_config_key', '_vnf_stash_pref', '_vnf_unstash_pref',
             '_vnf_reconcile_stashed_prefs', '_vnf_compute_afm_time',
             '_vnf_enable_auto_advance', '_vnf_disable_auto_advance',
             '_vnf_enable_fast_forward', '_vnf_disable_fast_forward',
             '_vnf_apply_turbo', '_vnf_restore_turbo', '_vnf_sync_turbo',
             '_vnf_install_turbo_pause_patch', '_vnf_remove_turbo_pause_patch']
    # Include the eventual ledger helpers while preserving a runnable baseline.
    names += [n.name for n in parse_shim_python().body
              if getattr(n, 'name', '').startswith('_vnf_pref_')]
    ns = load_shim_functions(*names, namespace={
        'renpy': NS(game=NS(preferences=prefs, persistent=persistent),
                    config=NS(allow_skipping=True, auto_forward_time=None),
                    exports=NS(pause=lambda **kw: None), pause=None, restart_interaction=lambda: None),
        'vnf_player': player, '_vnf_runtime': NS(preference_claims={},
                                               _vnf_auto_advance_active=False),
        '_vnf_fast_forward_saved_box': [None], '_vnf_turbo_saved_box': [None],
        '_vnf_turbo_pause_patch': [None], '_VNF_TURBO_MAX_PAUSE': .2,
        '_vnf_afm_intentionally_off': [False],
        '_vnf_log': lambda *a: None, '_vnf_text': str,
    })
    return ns, prefs, persistent


@pytest.mark.parametrize('profile', ['turbo', 'external', 'hybrid', 'hybrid_text', 'hybrid_audio'])
@pytest.mark.parametrize('reverse', [False, True])
def test_profile_off_then_fresh_init_restores_player(profile, reverse):
    ns, prefs, persistent = preference_session()
    original = vars(prefs).copy()
    settings = json.loads((Path(__file__).parents[1] / 'vnflight.default.json').read_text())['profiles'][profile]
    for key, value in list(settings.items())[::(-1 if reverse else 1)]:
        ns['_vnf_set_config_key'](key, value)
    for key in ('turbo', 'fast_forward', 'auto_advance', 'enabled'):
        ns['_vnf_set_config_key'](key, False, remote=False)
    assert vars(prefs) == original
    restarted, _, _ = preference_session(prefs, persistent)
    restarted['_vnf_reconcile_stashed_prefs']()
    assert vars(prefs) == original
    assert not persistent._vnf_stashed_prefs


def test_overlapping_afm_and_fast_forward_release_restores_first_value():
    ns, prefs, persistent = preference_session()
    for key, value in [('auto_advance', True), ('fast_forward', True),
                       ('fast_forward', False), ('auto_advance', False)]:
        ns['_vnf_set_config_key'](key, value)
    assert prefs.afm_time == 15 and prefs.afm_enable is False


def test_killed_session_restores_from_persistent_without_runtime_state():
    ns, prefs, persistent = preference_session()
    ns['_vnf_set_config_key']('text_cps', 45)
    ns['_vnf_set_config_key']('auto_advance', True)
    restarted, _, _ = preference_session(prefs, persistent)
    restarted['_vnf_reconcile_stashed_prefs']()
    assert vars(prefs) == dict(text_cps=30, afm_time=15, afm_enable=False, transitions=2)


def test_shutdown_persists_restored_values_after_engine_already_saved():
    ns, prefs, persistent = preference_session()
    saved = []
    ns['renpy'].persistent = NS(update=lambda force: saved.append((vars(prefs).copy(), persistent._vnf_stashed_prefs)))
    ns['_vnf_set_config_key']('text_cps', 45)
    ns['_vnf_pref_shutdown']()
    ns['_vnf_pref_shutdown']()  # quit callback then process atexit
    assert saved == [(dict(text_cps=30, afm_time=15, afm_enable=False, transitions=2), None)]


@pytest.mark.parametrize('original_afm', [False, True])
def test_releasing_auto_forward_restores_player_choice(original_afm):
    ns, prefs, persistent = preference_session()
    prefs.afm_enable = original_afm
    ns['_vnf_set_config_key']('auto_advance', True)
    ns['_vnf_set_config_key']('auto_advance', False)
    assert prefs.afm_enable is original_afm
    assert prefs.afm_time == 15


def test_ledger_claims_survive_store_namespace_rebinding():
    ns, prefs, persistent = preference_session()
    ns['_vnf_set_config_key']('turbo', True)
    runtime = ns['_vnf_runtime']
    restarted, _, _ = preference_session(prefs, persistent)
    restarted['_vnf_runtime'] = runtime
    restarted['_vnf_pref_release']('turbo')
    assert prefs.text_cps == 30 and prefs.transitions == 2


def test_failed_restore_retains_durable_recovery_value():
    class Locked:
        @property
        def text_cps(self):
            return 0
    ns, _, persistent = preference_session(Locked(), NS(_vnf_stashed_prefs={'text_cps': 30}))
    ns['_vnf_reconcile_stashed_prefs']()
    assert persistent._vnf_stashed_prefs == {'text_cps': 30}


def test_preference_writes_and_stashing_have_one_owner():
    module = parse_shim_python()
    managed = {'text_cps', 'afm_time', 'afm_enable', 'transitions'}
    violations = []
    for fn in module.body:
        if not isinstance(fn, ast.FunctionDef):
            continue
        for node in ast.walk(fn):
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store) and node.attr in managed:
                base = ast.unparse(node.value)
                if base != 'vnf_player':
                    violations.append((fn.name, base, node.attr))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id in ('_vnf_stash_pref', '_vnf_unstash_pref'):
                    assert fn.name in ('_vnf_pref_claim', '_vnf_pref_release')
    assert violations == []


@pytest.mark.parametrize('load_fails', [False, True])
def test_runtime_namespace_switch_reconciles_destination_then_replays_claims(load_fails):
    ns, prefs, persistent = preference_session()
    ns['_vnf_set_config_key']('text_cps', 45)
    ns['_vnf_set_config_key']('fast_forward', True)
    destination = NS(_preferences=NS(text_cps=0, afm_time=12, afm_enable=False, transitions=2),
                     _vnf_stashed_prefs={'text_cps': 22})
    renpy = ns['renpy']
    renpy.game.context = lambda: NS(init_phase=False)
    def load():
        if load_fails:
            raise IOError('unreadable namespace')
        return destination
    renpy.persistent = NS(backup={}, init=load, update=lambda: None)
    ns.update(_vnf_persistent_default_nodes=lambda: [], _vnf_log=lambda *a: None)
    # Use the actual persistent reload, preserving the existing functions'
    # globals so that mutations are inspected on the same runtime module.
    from test_shim_static import function_node
    node = function_node(parse_shim_python(), '_vnf_reload_persistent')
    exec(compile(ast.Module(body=[node], type_ignores=[]), '<reload>', 'exec'), ns)
    if load_fails:
        with pytest.raises(IOError):
            ns['_vnf_reload_persistent']()
    else:
        ns['_vnf_reload_persistent']()
    assert prefs.text_cps == 0 and prefs.afm_time == 1
    assert persistent._vnf_stashed_prefs['text_cps'] == (30 if load_fails else 22)
    ns['_vnf_set_config_key']('fast_forward', False)
    assert prefs.text_cps == 45
    ns['_vnf_set_config_key']('enabled', False, remote=False)
    assert prefs.text_cps == (30 if load_fails else 22)
    assert prefs.afm_time == (15 if load_fails else 12)
