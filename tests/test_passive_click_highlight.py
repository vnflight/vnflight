"""Passive ordinary-button feedback preserves native action and focus state."""
import ast
import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from hypothesis import given, settings, strategies as st

from test_shim_static import exec_shim_nodes, function_node, parse_shim_python


def fixture():
    class Fixed:
        _duplicatable = False
        def __init__(self): self.children = []
        def add(self, child): self.children.append(child)
        def visit_all(self, callback): callback(self)
        def per_interact(self): pass
    class Solid:
        def __init__(self, color, **kw): self.color, self.properties = color, kw
    class Dynamic:
        def __init__(self, callback): self.callback = callback
        def _unique(self): self._duplicatable = False
    widget = object()
    events, redraws, attached, claims = [], [], [], []
    runtime = NS(_vnf_button_observation_target=(widget, object(), 'Use Sword', 'panel', None, 'owned-test'),
                 _vnf_button_observation_start=1, _vnf_button_observation_focus_applied=False,
                 button_outline_displayable=None)
    focus = NS(widget=widget, x=10, y=20, w=100, h=30)
    ns = dict(_vnf_runtime=runtime, vnf_player=NS(enabled=True, lock_input_during_observation=True),
              _vnf_client=NS(_closed=False, push_event=events.append),
              _vnf_focus_snapshot_is_current=lambda: True,
              _vnf_claim_mouse_events=lambda *a: claims.append(a),
              _vnf_unblock_mouse=lambda: claims.append(('released',)),
              _vnf_receipt=lambda **kw: kw,
              renpy=NS(config=NS(screen_width=640, screen_height=480),
                  ui=NS(add=attached.append),
                  display=NS(focus=NS(focus_list=[focus], change_focus=lambda *a, **kw: pytest.fail('focus mutation')),
                      layout=NS(Fixed=Fixed, DynamicDisplayable=Dynamic), imagelike=NS(Solid=Solid),
                      render=NS(redraw=lambda *a: redraws.append(a)))))
    names = ('_vnf_key_class_attr', '_vnf_binding_instance_dict', '_vnf_style_prefix_passive',
             '_vnf_observation_widget', '_vnf_native_hover_role', '_vnf_sync_native_hover',
             '_vnf_selection_outline_wanted', '_vnf_button_outline_geometry', '_vnf_button_outline_frame',
             '_vnf_button_outline_overlay', '_vnf_show_button_outline', '_vnf_cancel_button_observation',
             '_vnf_register_engine_callback')
    tree = parse_shim_python()
    exec_shim_nodes([function_node(tree, name) for name in names], ns)
    # The shared loader installs real support functions; isolate only the
    # pygame claim boundary here (its ledger has dedicated adjacent tests).
    ns['_vnf_claim_mouse_events'] = lambda *a: claims.append(a)
    return NS(ns=ns, runtime=runtime, focus=focus, events=events, claims=claims, redraws=redraws, attached=attached)


def test_outline_draws_four_noninteractive_strips_and_never_changes_focus():
    f = fixture(); ns = f.ns
    ns['_vnf_button_outline_overlay']()
    owner = f.runtime._vnf_button_observation_target
    assert ns['_vnf_show_button_outline'](*owner[:1], 'Use Sword', 'panel')
    frame, delay = ns['_vnf_button_outline_frame'](0, 0)
    assert [c.properties for c in frame.children] == [
        dict(xpos=10, ypos=20, xsize=100, ysize=2),
        dict(xpos=10, ypos=48, xsize=100, ysize=2),
        dict(xpos=10, ypos=20, xsize=2, ysize=30),
        dict(xpos=108, ypos=20, xsize=2, ysize=30)]
    assert delay == .05
    assert f.runtime._vnf_button_observation_target is owner
    assert f.claims == [('interaction', ('MOUSEMOTION', 'MOUSEBUTTONDOWN', 'MOUSEBUTTONUP'))]
    assert f.redraws == [(f.runtime.button_outline_displayable, 0)]
    assert not any(hasattr(c, 'action') or hasattr(c, 'text') or hasattr(c, 'focusable') for c in frame.children)


@pytest.mark.parametrize('retire', ['disabled', 'client_closed', 'cancel_load', 'cancel_disable', 'completed', 'replacement'])
def test_outline_does_not_outlive_current_observation(retire):
    f = fixture(); ns = f.ns
    assert ns['_vnf_button_outline_frame'](0, 0)[0].children
    if retire == 'disabled': ns['vnf_player'].enabled = False
    elif retire == 'client_closed': ns['_vnf_client']._closed = True
    elif retire.startswith('cancel_'): ns['_vnf_cancel_button_observation'](retire)
    elif retire == 'completed': f.runtime._vnf_button_observation_target = None
    elif retire == 'replacement': f.runtime._vnf_button_observation_target = (object(),)
    frame, delay = ns['_vnf_button_outline_frame'](0, 0)
    assert frame.children == []
    assert delay == (.05 if retire == 'replacement' else None)
    if retire.startswith('cancel_'):
        assert f.claims == [('released',)]
        assert len(f.events) == 1 and f.events[0]['success'] is False
        assert f.events[0]['nonce'] == 'owned-test'


@given(st.lists(st.sampled_from(('arm', 'disable', 'enable', 'retire', 'replace', 'move')), min_size=1, max_size=35))
@settings(max_examples=35, deadline=None)
def test_owner_transition_model(operations):
    f = fixture(); ns = f.ns
    enabled, active, matched = True, True, True
    for operation in operations:
        if operation == 'arm':
            f.runtime._vnf_button_observation_target = (f.focus.widget,)
            active, matched = True, True
        elif operation == 'disable': ns['vnf_player'].enabled = enabled = False
        elif operation == 'enable': ns['vnf_player'].enabled = enabled = True
        elif operation == 'retire': f.runtime._vnf_button_observation_target = None; active = False
        elif operation == 'replace': f.focus.widget = object(); matched = False
        else: f.focus.x += 1
        frame, delay = ns['_vnf_button_outline_frame'](0, 0)
        assert bool(frame.children) == (enabled and active and matched)
        assert delay == (.05 if enabled and active else None)


@pytest.mark.parametrize('reason', ['disabled', 'closed'])
def test_disabled_or_retired_overlay_never_constructs_or_attaches(reason):
    f = fixture()
    if reason == 'disabled': f.ns['vnf_player'].enabled = False
    else: f.ns['_vnf_client']._closed = True
    f.ns['_vnf_button_outline_overlay']()
    assert f.runtime.button_outline_displayable is None and f.attached == []


@pytest.mark.parametrize('configuration', ['missing', 'disabled', 'enabled'])
def test_registered_outline_callback_uses_runtime_enablement_gate(configuration):
    f = fixture()
    tree = parse_shim_python()
    registration = [node for node in tree.body
                    if (isinstance(node, ast.Assign)
                        and isinstance(node.targets[0], ast.Name)
                        and node.targets[0].id == '_vnf_button_outline_overlay')
                    or (isinstance(node, ast.Expr)
                        and ast.unparse(node) == "_vnf_register_engine_callback('overlay_functions', _vnf_button_outline_overlay)")]
    assert len(registration) == 2
    f.ns['renpy'].config.overlay_functions = []
    original = f.ns['_vnf_button_outline_overlay']
    exec_shim_nodes(registration, f.ns)
    callback, = f.ns['renpy'].config.overlay_functions
    assert f.runtime.engine_callbacks['overlay_functions'] == [(callback, False)]
    assert callback is f.ns['_vnf_button_outline_overlay']
    assert callback._vnf_enabled_guard is True
    assert callback._vnf_source_callback is original
    if configuration == 'missing':
        del f.ns['vnf_player']
    else:
        f.ns['vnf_player'].enabled = configuration == 'enabled'
    callback()
    if configuration == 'enabled':
        assert f.runtime.button_outline_displayable is not None
        assert f.attached == [f.runtime.button_outline_displayable]
    else:
        assert f.runtime.button_outline_displayable is None and f.attached == []
    game_callback = lambda: None
    f.ns['renpy'].config.overlay_functions.append(game_callback)
    cleanup = function_node(tree, '_vnf_retire_previous_runtime')
    exec_shim_nodes([cleanup], f.ns)
    f.ns['_vnf_retire_previous_runtime'](None)
    assert f.ns['renpy'].config.overlay_functions == [game_callback]


def test_visual_only_reads_last_completed_geometry_during_next_frame_assembly():
    f = fixture()
    f.ns['_vnf_focus_snapshot_is_current'] = lambda: False
    frame, delay = f.ns['_vnf_button_outline_frame'](0, 0)
    assert len(frame.children) == 4 and delay == .05
    # Old geometry grants no new owner: disappearance from the completed
    # focus list or observation cancellation still hides the decoration.
    f.ns['renpy'].display.focus.focus_list = []
    assert f.ns['_vnf_button_outline_frame'](0, 0)[0].children == []


@pytest.mark.parametrize('missing', ['widget', 'x', 'y', 'w', 'h'])
def test_transient_missing_focus_geometry_only_hides_outline(missing):
    f = fixture()
    delattr(f.focus, missing)
    assert f.ns['_vnf_button_outline_geometry']() is None
    frame, delay = f.ns['_vnf_button_outline_frame'](0, 0)
    assert frame.children == [] and delay == .05


def test_legacy_and_modern_use_same_passive_overlay_for_buttons_and_choices():
    tree = parse_shim_python()
    registration = [n for n in tree.body if isinstance(n, ast.Expr) and isinstance(n.value, ast.Call)
                    and ast.unparse(n.value) == "_vnf_register_engine_callback('overlay_functions', _vnf_button_outline_overlay)"]
    assert len(registration) == 1  # Unconditional for SDK6, 7 and 8.
    f = fixture()
    f.ns['renpy'].config.overlay_functions = []
    exec_shim_nodes(registration, f.ns)
    f.ns['renpy'].config.overlay_functions[0]()
    first = f.runtime.button_outline_displayable
    f.ns['_vnf_button_outline_overlay']()
    assert f.attached == [first, first]  # Per-interaction attachment, same native runtime instance.
    click = ast.unparse(function_node(tree, '_vnf_execute_button_observation'))
    assert '_vnf_move_mouse' not in click and '_vnf_highlight_button' not in click
    assert '_vnf_show_button_outline' in click
    menu = ast.unparse(function_node(tree, '_vnf_apply_visual_highlight'))
    assert 'change_focus' not in menu and '_vnf_move_mouse' not in menu
    assert 'choice_outline_widget' in menu
    exec_shim_nodes([function_node(tree, '_vnf_state_lifetimes')], f.ns)
    lifetime = f.ns['_vnf_state_lifetimes']()
    assert lifetime['runtime']['button_outline_displayable'] == ('process', None)


@pytest.mark.parametrize('version', ['6.99.12', '7.5.2', '8.5.2'])
def test_actual_sdk_overlay_and_dynamic_displayable_definitions(version):
    records = json.loads((Path(__file__).parent / 'fixtures/engine_passive_outline.json').read_text())
    record = records[version]
    f = fixture(); ns = f.ns; r = ns['renpy']
    class Displayable:
        _duplicatable = False
        def __init__(self): self._args = None
        def _copy(self, args): return copy.copy(self)
    r.display.core = NS(Displayable=Displayable)
    r.display.displayable = NS(Displayable=Displayable)
    r.display.transform = NS(Transform=type('Transform', (), {}))
    r.easy = NS(displayable=lambda value: value)
    r.store = NS(suppress_overlay=False)
    r.game = NS(context=lambda: NS(scene_lists=NS(shown_window=False)))
    operations = []
    r.ui.layer = lambda value: operations.append(('layer', value))
    r.ui.close = lambda: operations.append(('close',))
    r.config.overlay_functions = [ns['_vnf_button_outline_overlay']]
    engine = dict(renpy=r, basestring=str)
    for row in record.values():
        assert hashlib.sha256(row['source'].encode()).hexdigest() == row['source_sha256']
        assert 'Permission is hereby granted' in row['license']
        exec(compile(row['source'], row['path'], 'exec'), engine)
    Displayable._unique = engine['_unique']
    r.display.layout.DynamicDisplayable = engine['DynamicDisplayable']
    r.ui.add = lambda displayable: f.attached.append(engine['_add'](displayable))
    original = engine['DynamicDisplayable'](ns['_vnf_button_outline_frame'])
    added = engine['_add'](original)
    assert (added is original) is (version == '6.99.12')
    engine['compute_overlay'](None)
    assert operations == [('layer', 'overlay'), ('close',)]
    d = f.runtime.button_outline_displayable
    assert f.attached == [d]
    assert d._duplicatable is False
    d.per_interact()
    d.update(0, 0)
    assert len(d.child.children) == 4
    assert f.redraws[-1] == (d, .05)
    # The preceding active frame scheduled a final clearing redraw already.
    f.ns['vnf_player'].enabled = False
    d.update(.5, .5)
    assert d.child.children == []
    f.ns['vnf_player'].enabled = True
    f.runtime._vnf_button_observation_target = None
    d.update(1, 1)
    assert d.child.children == []
    operations.clear(); r.store.suppress_overlay = True
    engine['compute_overlay'](None)
    assert operations == []  # Native overlay suppression is respected.


def test_overlay_redraw_without_unique_on_sdk6994():
    f = fixture()
    class LegacyDynamic:
        def __init__(self, callback): self.callback = callback
    f.ns['renpy'].display.layout.DynamicDisplayable = LegacyDynamic
    f.ns['_vnf_button_outline_overlay']()
    f.ns['_vnf_button_outline_overlay']()
    assert len(f.attached) == 2
    assert f.attached[0] is f.attached[1]
