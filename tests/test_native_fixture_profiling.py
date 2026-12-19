"""The owned drag fixture needs its direct witnesses, not a global profiler."""
import ast
import json
from pathlib import Path
import textwrap
from types import SimpleNamespace as NS

import pytest

from tools.native_differential.oracle import semantic_marks


FIXTURE = Path(__file__).resolve().parents[1] / 'tools/native_differential/fixture.rpy'
DRAGS = ('drag_other', 'drag_restart', 'drag_rebuild', 'drag_cancel', 'drag_disable')


def _blocks():
    source = FIXTURE.read_text(encoding='utf-8')
    init = ast.parse(textwrap.dedent(source.split('init 999 python:\n', 1)[1].split('\nscreen ', 1)[0]))
    dispatch = source.split('label start:\n', 1)[1].split('    python:\n', 1)[1]
    # The following disabled-containment save check is outside profile ownership.
    dispatch = dispatch.split("        if nd_options.get('case') == 'disabled_containment':", 1)[0]
    return init, ast.parse(textwrap.dedent(dispatch))


def _execute(nodes, namespace):
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(FIXTURE), 'exec'), namespace)


@pytest.mark.parametrize('driver', ['native', 'cli', 'mcp'])
@pytest.mark.parametrize('selected', [
    *[(case,) for case in DRAGS], DRAGS, None, (),
    ('key_precedence',), ('slider_integer',), ('slider_step',),
    ('nvl_absent_fresh',), ('nvl_transform_rebuild',), ('skip_policy',),
    ('drag_restart', 'key_precedence'), ('key_precedence', 'drag_restart'),
    ('drag_restart', 'nvl_transform_rebuild', 'skip_policy'), ('hover_nested',),
])
def test_fixture_dispatch_profiles_only_when_observers_are_needed(driver, selected):
    init, dispatch = _blocks()
    state = NS(profile=None, changes=[], calls=[], pauses=[])
    def setprofile(value):
        state.changes.append(value)
        state.profile = value
    namespace = dict(nd_driver=driver, nd_options={}, vnf_player=NS(),
        nd_sys=NS(getprofile=lambda: state.profile, setprofile=setprofile),
        nd_key=NS(up=lambda *args: None), nd_mouse=NS(reset=lambda: None),
        nd_control_key=lambda *args, **kwargs: None,
        nd_nvl_wait_for_stimulus=lambda: None, nd_skip_setup=lambda: None,
        nd_hovered=1, nd_unhovered=1, nd_selected=1, nd_hover_child_seen=True)
    player = namespace['vnf_player']
    player.enabled = driver != 'native'
    player.auto_skip_single_choice = True
    renpy = NS(store=NS(vnf_player=player) if player.enabled else NS(),
        version_tuple=(7, 5, 2), game=NS(context=lambda: object()),
        show_screen=lambda name: None, hide_screen=lambda name: None,
        pause=lambda seconds, **kwargs: state.pauses.append((seconds, kwargs)))
    namespace['renpy'] = renpy
    if selected is None:
        # Run the real default case selection, rather than copying its list.
        first = next(i for i, node in enumerate(init.body) if isinstance(node, ast.Assign)
                     and any(isinstance(t, ast.Name) and t.id == 'nd_cases' for t in node.targets))
        last = next(i for i, node in enumerate(init.body) if isinstance(node, ast.If)
                    and ast.unparse(node.test) == "nd_options.get('case')")
        _execute(init.body[first:last + 1], namespace)
    else:
        namespace['nd_cases'] = list(selected)
    _execute([node for node in init.body if isinstance(node, ast.FunctionDef)
              and node.name == 'nd_profile'], namespace)
    expected = None if selected and all(case in DRAGS for case in selected) else namespace['nd_profile']
    def begin(case):
        namespace['nd_current'] = dict(case=case, events=[])
    def boundary(*args, **kwargs):
        assert state.profile is expected
        state.calls.append(namespace['nd_current']['case'])
        return 'owned result'
    namespace.update(nd_begin=begin, nd_finish=lambda result: None, nd_write=lambda: None)
    renpy.call_screen = renpy.display_menu = boundary
    _execute(dispatch.body, namespace)
    assert player.auto_skip_single_choice is (driver == 'native')
    assert state.calls == namespace['nd_cases']
    assert state.changes == ([] if expected is None else [namespace['nd_profile'], None])
    assert state.profile is None
    assert state.pauses == [(.2, {'hard': True}) for case in namespace['nd_cases'] if case in DRAGS]


@pytest.mark.parametrize('driver', ['native', 'cli', 'mcp'])
@pytest.mark.parametrize('case', DRAGS)
def test_drag_witnesses_and_lifecycle_records_do_not_require_profiling(tmp_path, driver, case):
    init, _ = _blocks()
    source, target = NS(drag_name='Gem', x=100, y=100), NS(drag_name='Other socket')
    state = NS(grab=None, restarts=0, ended=[], builds=0, disabled=[])
    def build():
        state.builds += 1
    def restart():
        state.restarts += 1
    namespace = dict(nd_driver=driver, nd_options={}, nd_records=[], nd_current=None,
        nd_probe_root=str(tmp_path), nd_json=json, nd_build_group=build,
        nd_sys=NS(getprofile=lambda: None), nd_mouse=NS(mouse_buttons=[0, 0, 0]),
        config=NS(periodic_callbacks=[]))
    namespace['renpy'] = NS(version_only='7.5.2.22081402',
        store=NS(_vnf_set_config_key=lambda *args, **kwargs: state.disabled.append((args, kwargs))),
        get_screen=lambda name: object(), restart_interaction=restart,
        end_interaction=lambda value: state.ended.append(value),
        display=NS(focus=NS(get_grab=lambda: state.grab)))
    names = {'nd_write', 'nd_begin', 'nd_dragged', 'nd_lifecycle_tick', 'nd_dropped', 'nd_finish'}
    functions = [node for node in init.body if isinstance(node, ast.FunctionDef) and node.name in names]
    registration = next(node for node in init.body if isinstance(node, ast.Expr)
                        and ast.unparse(node) == 'config.periodic_callbacks.append(nd_lifecycle_tick)')
    _execute(functions + [registration], namespace)
    namespace['nd_begin'](case)
    state.grab, source.x = source, 250
    assert namespace['config'].periodic_callbacks == [namespace['nd_lifecycle_tick']]
    for _ in range(2):
        namespace['config'].periodic_callbacks[0]()
    assert state.restarts == int(case in ('drag_restart', 'drag_rebuild'))
    assert state.ended == (['drag_cancelled'] if case == 'drag_cancel' else [])
    assert state.builds == (0 if case == 'drag_other' else 2 if case == 'drag_rebuild' else 1)
    if case in ('drag_cancel', 'drag_rebuild'):
        result = 'drag_cancelled' if case == 'drag_cancel' else 'drag_rebuilt'
    else:
        source.x, source.y = 480, 80
        result = namespace['nd_dragged']([source], target)
        if case != 'drag_disable':
            assert result is None
            result = namespace['nd_dropped'](target, [source])
    state.grab = None
    namespace['nd_finish'](result)
    marks = json.loads((tmp_path / 'marks.json').read_text())
    assert marks['profile_restored'] is True
    assert marks['cases'][0]['pointer_clean'] is True
    assert state.disabled == ([(('enabled', False), {'remote': False})]
                              if case == 'drag_disable' and driver != 'native' else [])
    # The existing exact callback/result oracle rejects any missing witness.
    assert len(semantic_marks(marks, case)) == 1
