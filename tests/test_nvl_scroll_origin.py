"""Observable scroll trajectories against real SDK Adjustment implementations.

No renderer is started. Focus discovery, redraw and clock are controlled;
the fixture retains exact licensed SDK classes with provenance hashes.
"""
import ast
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st
from test_shim_static import parse_shim_python

SDK = json.loads((Path(__file__).parent / 'fixtures/engine_nvl_adjustments.json').read_text())
_NAMES = {'_vnf_screen_depth_exceeded', '_vnf_clock', '_vnf_is_viewport', '_vnf_choice_viewports', '_vnf_rebase_nvl_scroll', '_vnf_choice_scroll_live',
          '_vnf_choice_scroll_failed', '_vnf_choice_scroll_guard', '_vnf_choice_scroll_scope_current',
          '_vnf_choice_viewport_route', '_vnf_choice_viewport_route_matches',
          '_vnf_release_choice_scroll', '_vnf_choice_scroll_active',
          '_vnf_change_choice_scroll', '_VNFScrollState', '_vnf_find_nvl_viewport_adj', '_vnf_nvl_auto_scroll_tick',
          '_vnf_nvl_auto_scroll_tick_checked', '_vnf_engine_entry',
          '_vnf_nvl_scroll_in_progress', '_vnf_set_config_key', '_vnf_live_request_poll_scope', '_vnf_find_choice_scrollbar'}
_MODULE = parse_shim_python()
_CODE = compile(ast.Module(body=[node for node in _MODULE.body
    if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in _NAMES],
    type_ignores=[]), '<production NVL functions>', 'exec')


def environment(version, value=600, limit=600, delay=4, speed=0, cps=35):
    engine = dict(renpy=NS(object=NS(Object=object),
        display=NS(render=NS(redraw=lambda *a: None, invalidate=lambda *a: None)),
        exports=NS(restart_interaction=lambda: None)), adj_registered={})
    exec(compile(SDK[version]['Adjustment'], SDK[version]['path'], 'exec'), engine)
    adjustment = engine['Adjustment']
    clock = [100.0]
    viewport = type('Viewport', (), {})()
    viewport.yadjustment = adjustment(range=float(limit), value=value, page=500.0)
    focus = NS(screen=NS(screen_name=('nvl',)), widget=viewport)
    restarts = []
    player = NS(enabled=True, nvl_auto_scroll=True, nvl_auto_scroll_delay=delay,
                nvl_auto_scroll_speed=speed, reading_cps=cps)
    ns = dict(_VNF_NATIVE_OBJECT_TYPE=object, vnf_player=player,
            _vnf_time=NS(time=lambda: clock[0]),
            _vnf_time_monotonic=lambda: clock[0], _vnf_elapsed_time=lambda: clock[0],
            _vnf_validate_setting=lambda key, value, **kw: value,
            _vnf_runtime=NS(), _vnf_request=NS(poll_scope=None, request_id=None, scroll_claim=None),
            _VNF_CONTROL_EXCEPTIONS=(),
            _vnf_text=str, _vnf_log=lambda *args: None,
            renpy=NS(display=NS(focus=NS(focus_list=[focus]),
                               viewport=NS(Viewport=type(viewport))),
                     exports=NS(restart_interaction=lambda: restarts.append(clock[0]))))
    exec(_CODE, ns)
    ns['_vnf_scroll'] = ns['_VNFScrollState']()
    return ns, viewport, adjustment, clock, restarts


def test_viewport_discovery_caches_one_focus_generation_and_searches_large_trees():
    ns, _, _, _, _ = environment(next(iter(SDK)))
    reads = []
    class Container:
        def __init__(self, children):
            self.items = children
        @property
        def children(self):
            reads.append(1)
            return self.items
    Viewport = type('Viewport', (), {})
    Bar = type('Bar', (), {})
    adj = NS(range=100)
    viewport, bar = Viewport(), Bar()
    viewport.yadjustment = bar.adjustment = adj
    root = Container([viewport] + [Container([]) for _ in range(1400)])
    screen = NS(screen_name=('nvl',), child=root)
    display = ns['renpy'].display
    display.layout = NS(Container=Container, Viewport=Viewport)
    display.viewport = NS(Viewport=Viewport)
    display.focus.focus_list = [NS(screen=screen, widget=bar)]
    find = ns['_vnf_choice_viewports']
    assert find() == [(screen, viewport)]
    first = len(reads)
    assert first > 1400
    for _ in range(10):
        # A render creates fresh focus records without rebuilding the screen.
        display.focus.focus_list = [NS(screen=screen, widget=bar)]
        assert find() == [(screen, viewport)]
    assert len(reads) == first
    replacement = Viewport()
    replacement.yadjustment = adj
    # An interaction restart can update children while retaining the root.
    root.items = [replacement]
    ns['_vnf_runtime'].drag_interaction_serial = 1
    assert find() == [(screen, replacement)]
    screen.child = Container([replacement])
    assert find() == [(screen, replacement)]
    display.focus.focus_list = []
    assert find() == []
    ns['renpy'].exports.get_screen = lambda name: screen if name == 'nvl' else None
    assert find() == [(screen, replacement)]
    assert ns['_vnf_find_choice_scrollbar']() is adj
    first = len(reads)
    for _ in range(10):
        assert find() == [(screen, replacement)]
    assert len(reads) == first


@pytest.mark.parametrize('version', SDK)
@pytest.mark.parametrize('speed,cps,effective', [(0, 35, 17.5), (100, 35, 100), (0, 0, 50)])
def test_grown_page_reads_only_remaining_distance_and_keeps_bottom_grace(version, speed, cps, effective):
    ns, vp, _, clock, restarts = environment(version, speed=speed, cps=cps)
    tick, busy = ns['_vnf_nvl_auto_scroll_tick'], ns['_vnf_nvl_scroll_in_progress']
    tick()
    assert busy()
    clock[0] += 3
    assert not busy()
    vp.yadjustment.range = 660
    tick()
    start = clock[0]
    clock[0] = start + 4 + 30 / effective
    tick()
    assert vp.yadjustment.value == pytest.approx(630)
    assert busy()
    clock[0] = start + 4 + 60 / effective + .001
    tick()
    assert vp.yadjustment.value == 660
    assert busy()
    clock[0] += 2.01
    assert not busy()
    assert len(restarts) == 2


@pytest.mark.parametrize('version', SDK)
def test_viewer_retreat_and_forward_edit_receive_fresh_reading_delay(version):
    ns, vp, _, clock, _ = environment(version, value=300, limit=600, delay=1, speed=100)
    tick = ns['_vnf_nvl_auto_scroll_tick']
    tick()
    clock[0] += 2
    tick()
    assert vp.yadjustment.value == 400
    for destination in (120, 510):
        vp.yadjustment.change(destination)  # actual native viewer adjustment
        tick()
        clock[0] += .9
        tick()
        assert vp.yadjustment.value == destination
        clock[0] += .6
        tick()
        assert vp.yadjustment.value == destination + 50


@pytest.mark.parametrize('version', SDK)
def test_replacement_preserves_elapsed_pacing_and_collapse_starts_new_session(version):
    ns, vp, Adjustment, clock, _ = environment(version, value=300, limit=600, delay=1, speed=100)
    tick = ns['_vnf_nvl_auto_scroll_tick']
    tick()
    clock[0] += 2
    tick()
    vp.yadjustment = Adjustment(range=600.0, value=400, page=500.0)
    clock[0] += .5
    tick()
    assert vp.yadjustment.value == 450
    vp.yadjustment.range = 0
    tick()
    assert not ns['_vnf_nvl_scroll_in_progress']()
    vp.yadjustment = Adjustment(range=600.0, value=200, page=500.0)
    clock[0] += 40
    tick()
    assert vp.yadjustment.value == 200
    clock[0] += 1.5
    tick()
    assert vp.yadjustment.value == 250


@pytest.mark.parametrize('version', SDK)
def test_setting_disable_without_timer_then_reenable_excludes_disabled_time(version):
    ns, vp, _, clock, _ = environment(version, value=300, delay=1, speed=100)
    ns['_vnf_nvl_auto_scroll_tick']()
    ns['_vnf_set_config_key']('nvl_auto_scroll', False)
    clock[0] += 100
    # There are no scroll ticks while the real screen disables its timer.
    assert not ns['_vnf_nvl_scroll_in_progress']()
    ns['_vnf_set_config_key']('nvl_auto_scroll', True)
    ns['_vnf_nvl_auto_scroll_tick']()
    assert vp.yadjustment.value == 300
    clock[0] += 1.5
    ns['_vnf_nvl_auto_scroll_tick']()
    assert vp.yadjustment.value == 350


@pytest.mark.parametrize('version', SDK)
def test_native_raw_position_after_range_collapse_is_used_on_regrowth(version):
    ns, vp, _, clock, _ = environment(version, value=300, delay=1, speed=100)
    tick = ns['_vnf_nvl_auto_scroll_tick']
    tick()
    vp.yadjustment.range = 0
    tick()
    assert vp.yadjustment.value == 0
    vp.yadjustment.range = 600
    # Engine getter clamped the collapsed value but retained its raw position.
    assert vp.yadjustment.value == 300
    clock[0] += 30
    tick()
    assert vp.yadjustment.value == 300
    clock[0] += 1.5
    tick()
    assert vp.yadjustment.value == 350


def test_disabled_shim_tick_never_moves_and_enabled_setting_restarts_clock():
    ns, vp, _, clock, restarts = environment('7.5.2', value=300, delay=1, speed=100)
    tick = ns['_vnf_nvl_auto_scroll_tick']
    tick()
    ns['vnf_player'].enabled = False
    clock[0] += 50
    tick()
    assert vp.yadjustment.value == 300 and not restarts
    assert not ns['_vnf_nvl_scroll_in_progress']()
    ns['vnf_player'].fast_forward = False
    ns['vnf_player'].turbo = False
    ns['_vnf_refresh_dialogue_advance_preferences'] = lambda: None
    ns['_vnf_set_config_key']('enabled', True)
    tick()
    assert vp.yadjustment.value == 300
    clock[0] += 1.5
    tick()
    assert vp.yadjustment.value == 350


EVENTS = st.lists(st.tuples(st.sampled_from(['wait', 'grow', 'range', 'page', 'viewer',
                                           'replace', 'disable', 'enable']),
                          st.integers(min_value=0, max_value=30)), min_size=1, max_size=45)


@pytest.mark.parametrize('version', SDK)
@given(events=EVENTS)
@settings(max_examples=70, deadline=None)
def test_event_derived_piecewise_trajectory_with_growth_retreat_and_toggle(version, events):
    ns, vp, Adjustment, clock, _ = environment(version, value=120, limit=400, delay=.3, speed=100)
    tick, busy = ns['_vnf_nvl_auto_scroll_tick'], ns['_vnf_nvl_scroll_in_progress']
    # Independent schedule from external events, never reading shim state.
    value, limit, page, enabled = 120.0, 400.0, 500.0, True
    segment_time, segment_value, bottom_seen = clock[0], value, None
    tick()
    for event, n in events:
        adj = vp.yadjustment
        changed = False
        if event == 'wait':
            clock[0] += n / 10.0
        elif event in ('range', 'grow'):
            new_limit = n * 20.0 if event == 'range' else limit + n * 5.0
            changed = new_limit != limit
            limit = new_limit
            adj.range = limit
            value = min(value, limit)
            # Native getter clamps without rewriting the underlying raw value.
            # Use a fresh preserved-value adjustment so later growth has no
            # hidden pre-collapse raw position in this event model.
            vp.yadjustment = Adjustment(range=limit, value=value, page=page)
        elif event == 'page':
            new_page = 200 + n * 10.0
            changed = new_page != page
            page = new_page
            adj.page = page
        elif event == 'viewer':
            new_value = min(limit, n * 20.0)
            changed = new_value != value
            value = new_value
            adj.change(value)
        elif event == 'replace':
            vp.yadjustment = Adjustment(range=limit, value=value, page=page)
        elif event in ('disable', 'enable'):
            new_enabled = event == 'enable'
            changed = new_enabled != enabled
            enabled = new_enabled
            ns['_vnf_set_config_key']('nvl_auto_scroll', enabled)
        if changed:
            segment_time, segment_value, bottom_seen = clock[0], value, None
        if not enabled or limit <= 0:
            segment_time = None
            bottom_seen = None
        elif segment_time is None:
            segment_time, segment_value = clock[0], value
        if enabled and limit > 0:
            value = min(limit, segment_value + max(0, clock[0] - segment_time - .3) * 100)
        tick()
        actual = vp.yadjustment.value
        assert actual == pytest.approx(value)
        if enabled and limit > 0 and value >= limit:
            if bottom_seen is None:
                bottom_seen = clock[0]
            expected_busy = clock[0] - bottom_seen < 2
        else:
            expected_busy = enabled and limit > 0
        assert busy() is expected_busy
