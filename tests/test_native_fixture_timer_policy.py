"""Owned witnesses must keep ticking without adding an agent decision."""
import ast
from pathlib import Path
import textwrap
from types import SimpleNamespace as NS

import pytest

from test_timed_choices import ENGINES, decision_timer


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('engine', ENGINES)
@pytest.mark.parametrize('scenario', ['nvl_absent_fresh', 'nvl_transform_rebuild',
                                      'menu_interruption', 'dialogue_cover'])
def test_owned_witness_keeps_native_timer_without_a_release_act(engine, scenario):
    timer = decision_timer(engine)
    timer.player.timer_start = 'observed'
    namespace = dict(vnf_player=timer.player)
    if scenario.startswith('nvl_'):
        path = ROOT / 'tools/native_differential/fixture.rpy'
        source = path.read_text(encoding='utf-8').split('label start:\n', 1)[1]
        source = source.split('    python:\n', 1)[1].split('\n    call screen nd_complete', 1)[0]
        tree = ast.parse(textwrap.dedent(source))
        branch = next(node for node in ast.walk(tree) if isinstance(node, ast.If)
                      and ast.unparse(node.test) == "nd_case.startswith('nvl_')"
                      and any(isinstance(child, ast.Attribute) and child.attr == 'display_menu'
                              for child in ast.walk(node)))
        namespace.update(nd_driver='cli', nd_case=scenario,
                         nd_nvl_wait_for_stimulus=lambda: None,
                         renpy=NS(display_menu=lambda *a, **kw: None))
        exec(compile(ast.Module(body=branch.body, type_ignores=[]), str(path), 'exec'), namespace)
    else:
        name, begin, end = (
            ('interaction_safety.rpy', 'label start:\n', '    show screen fe_side')
            if scenario == 'menu_interruption' else
            ('dialogue_extend.rpy', '    $ renpy.change_language(None)\n',
             '    show screen de_visible_cover'))
        path = ROOT / 'tools/fixtures' / name
        source = path.read_text(encoding='utf-8').split(begin, 1)[1].split(end, 1)[0]
        statements = '\n'.join(line.strip()[2:] for line in source.splitlines()
                               if line.strip().startswith('$ '))
        exec(compile(statements, str(path), 'exec'), namespace)
    # Actual SDK Timer/TimerState plus actual shim wrapper and owner policy.
    # No release command or fabricated observer mark may make this succeed.
    timer.tick(0)
    timer.tick(3)
    assert timer.p.fired == ['native action']
