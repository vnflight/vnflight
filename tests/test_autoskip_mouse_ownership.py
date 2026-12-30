"""Mouse policy is restored only when its final shim owner departs."""
import sys
from types import SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st

from test_shim_static import load_shim_functions


class MouseEvents:
    def __init__(self, initial):
        self.blocked = dict(enumerate(initial))
        self.fail = False

    def get_blocked(self, event):
        if self.fail:
            raise RuntimeError('pygame unavailable')
        return self.blocked[event]

    def set_blocked(self, event):
        if self.fail:
            raise RuntimeError('pygame unavailable')
        self.blocked[event] = True

    def set_allowed(self, event):
        if self.fail:
            raise RuntimeError('pygame unavailable')
        self.blocked[event] = False


def mouse_pipeline(monkeypatch, initial=(False, False, False)):
    events = MouseEvents(initial)
    monkeypatch.setitem(sys.modules, 'pygame_sdl2', NS(event=events, MOUSEMOTION=0, MOUSEBUTTONDOWN=1, MOUSEBUTTONUP=2))
    player = NS(enabled=True, auto_skip_single_choice=True, lock_input_during_observation=True, choice_highlight_delay=3.0,
                scrape_visible_list=None, scrape_screens_delay=0.0)
    contexts = [object()]
    ns = load_shim_functions('_vnf_periodic_auto_resolve', '_vnf_apply_visual_highlight',
                            '_vnf_observe_legacy_menu', '_vnf_choice_return_value',
                            '_vnf_block_mouse', '_vnf_unblock_mouse', namespace={
        'vnf_player': player, '_vnf_time_monotonic': lambda: 8.0,
        '_vnf_request': NS(), '_vnf_move_mouse': lambda *a: None,
        '_vnf_time': NS(time=lambda: 0),
        'renpy': NS(game=NS(contexts=contexts, context=lambda: contexts[-1]),
                    text=NS(extras=NS(filter_text_tags=lambda text, **kw: text)),
                    display=NS(focus=NS(change_focus=lambda *a, **kw: None)),
                    config=NS(screen_width=800, screen_height=600),
                    exports=NS(end_interaction=lambda value: None))})
    ns['_vnf_screen_input_snapshot'] = lambda: ([], [])
    ns['_vnf_hidden_menu_indices'] = lambda menu: []
    ns['_vnf_runtime'].active_menu_serial = 1
    ns['_vnf_highlight_choice'] = lambda index, **kw: ns['_vnf_apply_visual_highlight'](NS(widget=object(), x=0,y=0,w=10,h=10), 'Continue', **kw)
    return ns, events, contexts


def arm(ns):
    state = ns['_vnf_autoskip']
    state.resolve_owner = ns['_vnf_runtime'].active_menu_serial
    state.resolve_depth = len(ns['renpy'].game.contexts)
    state.resolve_context = ns['renpy'].game.context()
    state.resolve_timeline = ns['_vnf_runtime'].timeline_serial
    state.resolve_value = 'continue'
    state.resolve_choices = [{'label': 'Continue', 'index': 1}]
    state.resolve_after = 10.0
    items = (('Continue', 'continue'),)
    location = ('owned-autoskip.rpy', 100)
    state.resolve_native_input = (state.resolve_owner, state.resolve_timeline,
        state.resolve_context, state.resolve_depth, (), None)
    state.resolve_menu = dict(native_input=state.resolve_native_input,
        value_map={1: 'continue'}, choices=state.resolve_choices,
        frame=dict(items=items, location=location, legacy_rendered=False, sdk_renderer=True,
                   resolved_by=None, index=None))
    # Supply the actual legacy-render observation, not a permissive planner stub.
    ns['_vnf_observe_legacy_menu'](items, location=location)
    assert state.resolve_menu['frame']['legacy_rendered']


@settings(max_examples=70, deadline=None)
@given(initial=st.tuples(st.booleans(), st.booleans(), st.booleans()),
       operations=st.lists(st.sampled_from(['auto_on','auto_off','other_on','other_off','retire']), min_size=1,max_size=40))
def test_claim_sequences_restore_original_host_policy_only_after_final_release(initial, operations):
    with pytest.MonkeyPatch.context() as patch:
        ns, events, _ = mouse_pipeline(patch, initial)
        owners = set()
        for op in operations:
            if op.endswith('_on'):
                owner = ('autoskip', 1) if op == 'auto_on' else 'interaction'
                owners.add(owner)
                ns['_vnf_claim_mouse_events'](owner, ('MOUSEMOTION','MOUSEBUTTONDOWN','MOUSEBUTTONUP'))
            elif op.endswith('_off'):
                owner = ('autoskip', 1) if op == 'auto_off' else 'interaction'
                owners.discard(owner)
                ns['_vnf_release_mouse_claim'](owner)
            else:
                owners.clear()
                ns['_vnf_release_mouse_claim'](None, all_owners=True)
            assert tuple(events.blocked[i] for i in range(3)) == tuple(bool(owners) or x for x in initial)


@pytest.mark.parametrize('exit_kind', ['clear','reset','stale','disabled'])
def test_autoskip_exit_releases_its_claim_without_releasing_other_observation(monkeypatch, exit_kind):
    ns, events, _ = mouse_pipeline(monkeypatch)
    arm(ns)
    ns['_vnf_periodic_auto_resolve']()
    assert all(events.blocked.values())
    ns['_vnf_block_mouse']()
    if exit_kind in ('clear','reset'):
        getattr(ns['_vnf_autoskip'], 'clear_resolve' if exit_kind == 'clear' else 'reset')()
    else:
        if exit_kind == 'stale':
            ns['_vnf_runtime'].active_menu_serial += 1
        else:
            ns['vnf_player'].enabled = False
        ns['_vnf_periodic_auto_resolve']()
    assert events.blocked == {0:False,1:True,2:True}
    ns['_vnf_unblock_mouse']()
    assert events.blocked == {0:False,1:True,2:True}
    ns['_vnf_release_mouse_claim']('external_request')
    assert not any(events.blocked.values())


def test_context_suspension_releases_before_highlighting_and_resume_reclaims(monkeypatch):
    ns, events, contexts = mouse_pipeline(monkeypatch)
    arm(ns)
    contexts.append(object())
    ns['_vnf_periodic_auto_resolve']()
    assert not any(events.blocked.values())
    contexts.pop()
    ns['_vnf_periodic_auto_resolve']()
    assert all(events.blocked.values())
    contexts.append(object())
    ns['_vnf_periodic_auto_resolve']()
    assert not any(events.blocked.values()) and not ns['_vnf_autoskip'].highlighted
    contexts.pop()
    ns['_vnf_periodic_auto_resolve']()
    assert all(events.blocked.values())


def test_pygame_failure_keeps_original_state_for_later_cleanup(monkeypatch):
    ns, events, _ = mouse_pipeline(monkeypatch, (True,False,True))
    ns['_vnf_claim_mouse_events'](('autoskip',1), ('MOUSEMOTION','MOUSEBUTTONDOWN','MOUSEBUTTONUP'))
    events.fail = True
    ns['_vnf_release_mouse_claim'](('autoskip',1))
    assert len(ns['_vnf_runtime'].mouse_event_claims) == 3
    events.fail = False
    ns['_vnf_release_mouse_claim'](('autoskip',1))
    assert events.blocked == {0:True,1:False,2:True}
    assert not ns['_vnf_runtime'].mouse_event_claims


@pytest.mark.parametrize('cleanup', ['disable', 'retire'])
@pytest.mark.parametrize('initial_failure', [False, True])
def test_real_disable_and_retirement_cleanup_restore_all_shim_claims(monkeypatch, cleanup, initial_failure):
    ns, events, _ = mouse_pipeline(monkeypatch, (False,True,False))
    # Load the production entry points into the same owned runtime/ledger.
    ns = load_shim_functions('_vnf_set_config_key', '_vnf_finish_retirement',
                            '_vnf_retry_mouse_cleanup', namespace=ns)
    ns['vnf_player'].fast_forward = False
    ns['_vnf_restore_turbo'] = lambda: None
    ns['_vnf_disable_fast_forward'] = lambda: None
    ns['_vnf_pref_restore_all'] = lambda: None
    ns['_vnf_client'] = NS(_retirement_cleanup_pending=True)
    ns['_vnf_tb_module'] = NS(print_exc=lambda: pytest.fail('cleanup raised'))
    arm(ns)
    ns['_vnf_periodic_auto_resolve']()
    ns['_vnf_block_mouse']()
    events.fail = initial_failure
    if cleanup == 'disable':
        ns['_vnf_set_config_key']('enabled', False, remote=False)
    else:
        ns['_vnf_finish_retirement']()
        assert not ns['_vnf_client']._retirement_cleanup_pending
    assert not ns['vnf_player'].enabled
    assert ns['_vnf_autoskip'].resolve_value is None
    if initial_failure:
        assert ns['_vnf_runtime'].mouse_event_claims
        assert all(not claim['owners'] for claim in ns['_vnf_runtime'].mouse_event_claims.values())
        events.fail = False
        # The real unguarded scheduler entry runs while the shim is disabled.
        ns['_vnf_retry_mouse_cleanup']()
    assert events.blocked == {0:False,1:True,2:False}
    assert not ns['_vnf_runtime'].mouse_event_claims


def test_failed_initial_pygame_read_never_invents_original_policy(monkeypatch):
    ns, events, _ = mouse_pipeline(monkeypatch, (True,False,True))
    events.fail = True
    ns['_vnf_claim_mouse_events'](('autoskip',1), ('MOUSEMOTION',))
    assert not ns['_vnf_runtime'].mouse_event_claims
    events.fail = False
    ns['_vnf_claim_mouse_events'](('autoskip',1), ('MOUSEMOTION',))
    ns['_vnf_release_mouse_claim'](('autoskip',1))
    assert events.blocked == {0:True,1:False,2:True}


def test_cleanup_tick_never_releases_an_active_owner(monkeypatch):
    ns, events, _ = mouse_pipeline(monkeypatch)
    ns = load_shim_functions('_vnf_retry_mouse_cleanup', namespace=ns)
    ns['_vnf_claim_mouse_events'](('autoskip',1), ('MOUSEMOTION',))
    ns['_vnf_block_mouse']()
    ns['vnf_player'].enabled = False
    ns['_vnf_retry_mouse_cleanup']()
    assert all(events.blocked.values())


def test_mouse_cleanup_is_registered_without_enabled_gate():
    import ast
    from test_shim_static import parse_shim_python
    calls = [node for node in ast.walk(parse_shim_python()) if isinstance(node, ast.Call)]
    assert any(isinstance(call.func, ast.Name)
               and call.func.id == '_vnf_register_engine_callback'
               and len(call.args) == 2 and isinstance(call.args[0], ast.Constant)
               and call.args[0].value == 'periodic_callbacks'
               and isinstance(call.args[1], ast.Name)
               and call.args[1].id == '_vnf_retry_mouse_cleanup' for call in calls)
