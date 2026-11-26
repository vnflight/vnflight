"""Owned autoskip survives overlays without dismissing their interactions."""
from types import SimpleNamespace as NS

import pytest
from hypothesis import example, given, settings, strategies as st

from test_autoskip_mouse_ownership import arm, mouse_pipeline
from test_shim_static import load_shim_functions


def pipeline(monkeypatch, legacy_engine=False):
    ns, mouse, contexts = mouse_pipeline(monkeypatch)
    env = dict(now=8.0, modal=False, guard=False, nonmodal=False, unavailable=False)
    ended, transformed = [], []
    ns['vnf_player'].scrape_visible_list = None
    ns['vnf_player'].debug = False
    ns['_vnf_time_monotonic'] = lambda: env['now']
    ns['_VNF_VISIBLE_SCRAPE_SKIP'] = set()
    class ScreenDisplayable:
        def __init__(self, name):
            self.child = object()
            self.tag, self.layer, self.phase = name, 'screens', 1
            self.modal = name == 'modal'
            self.scope = {}
            # SDK6 has no Screen.sensitive contract; the real helper bypasses it.
            self.screen = NS() if legacy_engine else NS(sensitive=True)
    ns['renpy'].config.layers = ['screens']
    ns['renpy'].config.top_layers = []
    ns['renpy'].display.screen = NS(ScreenDisplayable=ScreenDisplayable, OLD=4, HIDE=3)
    ns['renpy'].python = NS(py_eval=lambda expression, **kwargs: expression)
    ns['_vnf_is_renpy6'] = legacy_engine
    screens = {name: ScreenDisplayable(name) for name in ('modal', 'guard', 'nonmodal')}
    visible = lambda: [(name, screen) for name, screen in screens.items() if env[name]]
    def scene_lists():
        if env['unavailable']:
            raise RuntimeError('screen observation unavailable')
        # All supported SDKs expose actual ordered SceneList.layers entries.
        return NS(layers={'screens': [NS(tag=name, displayable=screen)
                                     for name, screen in visible()]})

    def get_screen(name, layer=None):
        if env['unavailable']:
            raise RuntimeError('screen lookup unavailable')
        return screens.get(name) if env.get(name) else None

    ns['renpy'].exports.scene_lists = scene_lists
    ns['renpy'].exports.get_screen = get_screen
    ns['renpy'].exports.end_interaction = ended.append
    # The screen walker is the engine-shaped boundary; discovery, transform
    # dispatch, pause refresh, modal fallback, resolver and mouse ledger are real.
    ns['_vnf_walk_screen'] = lambda screen, data, **walk: None
    ns = load_shim_functions('_vnf_refresh_transform_pause_reasons',
        '_vnf_get_showing_screens', '_vnf_apply_screen_transforms',
        '_vnf_has_modal_overlay', namespace=ns)

    def guard_transform(rows):
        transformed.append([row['_tag'] for row in rows])
        if any(row['_tag'] == 'guard' for row in rows):
            ns['_vnf_autoskip'].pause_reasons.append('owned test guard')
        return rows

    ns['_vnf_screen_transforms'] = [(50, guard_transform)]
    # Resolver was originally loaded by mouse_pipeline; load it into the same
    # namespace as the real refresh and modal helpers.
    ns = load_shim_functions('_vnf_periodic_auto_resolve', namespace=ns)
    return ns, mouse, contexts, env, ended, transformed


@pytest.mark.parametrize('legacy_engine', [False, True])
@pytest.mark.parametrize('blocker', ['modal', 'guard'])
def test_live_overlay_releases_only_autoskip_claim_and_resumes_once(monkeypatch, legacy_engine, blocker):
    ns, mouse, _, env, ended, transformed = pipeline(monkeypatch, legacy_engine)
    arm(ns)
    ns['_vnf_periodic_auto_resolve']()
    assert all(mouse.blocked.values())
    state = ns['_vnf_autoskip']
    owner, choices, deadline = state.resolve_owner, state.resolve_choices, state.resolve_after
    ns['_vnf_block_mouse']()
    env[blocker] = True
    env['now'] = 12.0
    for _ in range(3):
        ns['_vnf_periodic_auto_resolve']()
        assert not ended
        assert not state.highlighted
        assert (state.resolve_owner, state.resolve_after) == (owner, deadline)
        assert state.resolve_choices is choices and state.resolve_value == 'continue'
        assert mouse.blocked == {0: False, 1: True, 2: True}
    assert transformed
    if blocker == 'guard':
        assert state.pause_reasons == ['owned test guard']
    env[blocker] = False  # All screens disappear: refresh must drop the old hold.
    ns['_vnf_periodic_auto_resolve']()
    ns['_vnf_periodic_auto_resolve']()
    assert ended == ['continue']
    assert not state.pause_reasons
    assert state.resolve_value is None
    assert mouse.blocked == {0: False, 1: True, 2: True}
    ns['_vnf_unblock_mouse']()
    # Releasing observation cannot release the newly active external request.
    assert mouse.blocked == {0: False, 1: True, 2: True}
    ns['_vnf_release_mouse_claim']('external_request')
    assert not any(mouse.blocked.values())


def test_real_refresh_clears_guard_when_last_visible_screen_disappears(monkeypatch):
    ns, _, _, env, _, _ = pipeline(monkeypatch)
    env['guard'] = True
    assert ns['_vnf_refresh_transform_pause_reasons']()
    env['guard'] = False
    assert not ns['_vnf_refresh_transform_pause_reasons']()
    assert ns['_vnf_autoskip'].pause_reasons == []


@pytest.mark.parametrize('explicit_list', [False, True])
@pytest.mark.parametrize('known_guard', [False, True])
def test_unknown_discovery_holds_pending_until_confirmed_empty(monkeypatch, explicit_list, known_guard):
    ns, mouse, _, env, ended, _ = pipeline(monkeypatch)
    if explicit_list:
        ns['vnf_player'].scrape_visible_list = ['guard']
    arm(ns)
    env.update(now=12.0, guard=known_guard)
    if known_guard:
        ns['_vnf_periodic_auto_resolve']()
        assert ns['_vnf_autoskip'].pause_reasons == ['owned test guard']
    ns['_vnf_block_mouse']()
    env['unavailable'] = True
    for _ in range(2):
        ns['_vnf_periodic_auto_resolve']()
        assert ended == [] and ns['_vnf_autoskip'].resolve_value == 'continue'
        assert ns['_vnf_autoskip'].resolve_after == 10.0
        assert mouse.blocked == {0: False, 1: True, 2: True}
        assert ns['_vnf_autoskip'].pause_reasons == (['owned test guard'] if known_guard else [])
    env.update(unavailable=False, guard=False)
    ns['_vnf_periodic_auto_resolve']()
    ns['_vnf_periodic_auto_resolve']()
    assert ended == ['continue'] and ns['_vnf_autoskip'].pause_reasons == []


def test_modal_native_observation_failure_is_unknown_even_after_empty_explicit_scrape(monkeypatch):
    ns, _, _, env, ended, _ = pipeline(monkeypatch)
    ns['vnf_player'].scrape_visible_list = []
    arm(ns)
    env.update(now=12.0, modal=True)
    original = ns['renpy'].exports.scene_lists
    observations = []

    def unavailable():
        observations.append(True)
        if len(observations) == 2:
            raise RuntimeError('fresh modal observation unavailable')
        return original()

    ns['renpy'].exports.scene_lists = unavailable
    ns['_vnf_periodic_auto_resolve']()
    assert len(observations) == 2  # empty explicit scrape then fresh modal gate
    assert not ended and ns['_vnf_autoskip'].resolve_value == 'continue'
    ns['renpy'].exports.scene_lists = original
    ns['_vnf_periodic_auto_resolve']()
    assert not ended  # successful observation still finds the modal
    env['modal'] = False
    ns['_vnf_periodic_auto_resolve']()
    assert ended == ['continue']


def test_partial_explicit_lookup_cannot_replace_a_known_guard_with_empty_reasons(monkeypatch):
    ns, _, _, env, ended, _ = pipeline(monkeypatch)
    ns['vnf_player'].scrape_visible_list = ['nonmodal', 'guard']
    env.update(now=12.0, nonmodal=True, guard=True)
    arm(ns)
    ns['_vnf_periodic_auto_resolve']()
    original = ns['renpy'].exports.get_screen

    def partial(name):
        if name == 'guard':
            raise RuntimeError('one screen lookup failed')
        return original(name)

    ns['renpy'].exports.get_screen = partial
    ns['_vnf_periodic_auto_resolve']()
    assert not ended and ns['_vnf_autoskip'].pause_reasons == ['owned test guard']
    ns['renpy'].exports.get_screen = original
    env.update(nonmodal=False, guard=False)
    ns['_vnf_periodic_auto_resolve']()
    assert ended == ['continue']


@pytest.mark.parametrize('deadline', [0, 10.0])
def test_nonmodal_unguarded_overlay_does_not_block_autoskip(monkeypatch, deadline):
    ns, _, _, env, ended, transformed = pipeline(monkeypatch)
    arm(ns)
    ns['_vnf_autoskip'].resolve_after = deadline
    env.update(now=12.0, nonmodal=True)
    ns['_vnf_periodic_auto_resolve']()
    assert ended == ['continue'] and transformed == [['nonmodal']]


@pytest.mark.parametrize('blocker', ['modal', 'guard'])
@pytest.mark.parametrize('deadline', [0, 10.0])
def test_overlay_blocks_before_any_highlight_or_dispatch(monkeypatch, blocker, deadline):
    ns, mouse, _, env, ended, _ = pipeline(monkeypatch)
    arm(ns)
    ns['_vnf_autoskip'].resolve_after = deadline
    env[blocker] = True
    env['now'] = 12.0
    ns['_vnf_periodic_auto_resolve']()
    assert not ended and not any(mouse.blocked.values())
    assert not ns['_vnf_autoskip'].highlighted
    assert ns['_vnf_autoskip'].resolve_after == deadline
    assert ns['_vnf_autoskip'].resolve_value == 'continue'


@pytest.mark.parametrize('change', ['disable', 'owner', 'depth', 'replace'])
def test_transform_callback_cannot_dispatch_stale_menu_or_clear_new_owner(monkeypatch, change):
    ns, mouse, contexts, env, ended, _ = pipeline(monkeypatch)
    arm(ns)
    ns['_vnf_periodic_auto_resolve']()
    ns['_vnf_block_mouse']()
    env.update(now=12.0, nonmodal=True)

    def invalidate(rows):
        if change == 'disable':
            ns['vnf_player'].enabled = False
        elif change == 'depth':
            contexts.append(object())
        else:
            ns['_vnf_runtime'].active_menu_serial = 2
            if change == 'replace':
                ns['_vnf_autoskip'].clear_resolve()
                arm(ns)
        return rows

    ns['_vnf_screen_transforms'][:] = [(50, invalidate)]
    ns['_vnf_periodic_auto_resolve']()
    assert not ended
    assert mouse.blocked == {0: False, 1: True, 2: True}
    if change in ('disable', 'owner'):
        assert ns['_vnf_autoskip'].resolve_value is None
    else:
        assert ns['_vnf_autoskip'].resolve_value == 'continue'
        assert ns['_vnf_autoskip'].resolve_owner == (2 if change == 'replace' else 1)


@settings(max_examples=90, deadline=None)
@example(['disable', 'other_on'])
@example(['other_on', 'other_off'])
@given(st.lists(st.sampled_from([
    'arm', 'time', 'tick', 'modal_on', 'modal_off', 'guard_on', 'guard_off',
    'nonmodal_on', 'nonmodal_off', 'depth_on', 'depth_off', 'owner_change',
    'disable', 'enable', 'other_on', 'other_off',
    'observation_lost', 'observation_recovered',
]), min_size=1, max_size=45))
def test_generated_transitions_match_owned_menu_model(operations):
    with pytest.MonkeyPatch.context() as patch:
        ns, mouse, contexts, env, ended, _ = pipeline(patch)
        # Declarative model tracks menu identity and elapsed time independently
        # of the production resolver state or pause/highlight implementation.
        now, owner, pending, highlighted, other = 8.0, 1, None, False, False
        native_contexts = [contexts[0], object()]
        enabled, modal, guard, depth = True, False, False, 1
        expected = []
        for operation in operations:
            if operation == 'arm':
                ns['_vnf_autoskip'].clear_resolve()
                arm(ns)
                ns['_vnf_autoskip'].resolve_depth = depth
                ns['_vnf_autoskip'].resolve_after = now + 2
                pending, highlighted = (owner, depth, now + 2), False
            elif operation == 'time':
                now += 3
                env['now'] = now
            elif operation in ('modal_on', 'modal_off', 'guard_on', 'guard_off',
                               'nonmodal_on', 'nonmodal_off'):
                field, switch = operation.split('_')
                env[field] = switch == 'on'
                modal, guard = env['modal'], env['guard']
            elif operation in ('depth_on', 'depth_off'):
                depth = 2 if operation == 'depth_on' else 1
                contexts[:] = native_contexts[:depth]
            elif operation == 'owner_change':
                owner += 1
                ns['_vnf_runtime'].active_menu_serial = owner
            elif operation in ('disable', 'enable'):
                enabled = operation == 'enable'
                ns['vnf_player'].enabled = enabled
            elif operation in ('observation_lost', 'observation_recovered'):
                env['unavailable'] = operation == 'observation_lost'
            elif operation in ('other_on', 'other_off'):
                if operation == 'other_on':
                    # Disabled automation cannot acquire a new mouse claim;
                    # existing claims still belong to their previous owner.
                    other = other or enabled
                    ns['_vnf_block_mouse']()
                else:
                    other = False
                    # End the external request that acquired the claim.
                    # Releasing an observation must leave that claim alone.
                    ns['_vnf_release_mouse_claim']('external_request')
            else:
                if not enabled or (pending is not None and pending[0] != owner):
                    pending, highlighted = None, False
                elif pending is not None:
                    if pending[1] != depth or modal or guard or env['unavailable']:
                        highlighted = False
                    elif now >= pending[2]:
                        expected.append('continue')
                        pending, highlighted = None, False
                    else:
                        highlighted = True  # fixed highlight delay exceeds the 2s hold
                ns['_vnf_periodic_auto_resolve']()
            assert ended == expected
            assert bool(ns['_vnf_autoskip'].resolve_value is not None) == (pending is not None)
            assert ns['_vnf_autoskip'].highlighted == highlighted
            assert mouse.blocked == {0: highlighted, 1: highlighted or other, 2: highlighted or other}
            if pending is not None:
                assert (ns['_vnf_autoskip'].resolve_owner,
                        ns['_vnf_autoskip'].resolve_depth,
                        ns['_vnf_autoskip'].resolve_after) == pending
