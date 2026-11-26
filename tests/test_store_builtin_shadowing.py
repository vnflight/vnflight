"""Game variables named like built-ins must not break the shim.

Shim functions use the game store as globals, so ``default sum = 0`` or
``$ next = "chapter_2"`` shadowed the built-in for every shim function (the
outbox raised on every push; every choice row was dropped). The shim calls the
built-ins Ren'Py's common code does not rely on through ``_vnf_bi_`` aliases
captured at init -990.
"""
import ast

from python_runtime_helpers import SHIM_BUILTIN_ALIASES
from test_shim_static import parse_shim_python
from test_custom_menu_value_binding import CAPTIONED, plan_for


def _alias_snapshot(module):
    return next(node for node in module.body if isinstance(node, ast.Assign)
                and isinstance(node.targets[0], ast.Tuple)
                and all(isinstance(e, ast.Name) and e.id.startswith("_vnf_bi_") for e in node.targets[0].elts))


def test_shim_never_looks_up_a_protected_builtin_directly():
    module = parse_shim_python()
    snapshot = set(map(id, ast.walk(_alias_snapshot(module))))  # the one place that reads them
    direct = sorted({(node.id, node.lineno) for node in ast.walk(module)
                     if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
                     and node.id in SHIM_BUILTIN_ALIASES and id(node) not in snapshot})
    assert not direct, ("Call these through their _vnf_bi_ alias (or rename the local): %r" % direct[:20])


def test_alias_snapshot_covers_exactly_the_protected_builtins():
    snapshot = _alias_snapshot(parse_shim_python())
    targets = [element.id[len("_vnf_bi_"):] for element in snapshot.targets[0].elts]
    sources = [element.id for element in snapshot.value.elts]
    assert targets == sources == list(SHIM_BUILTIN_ALIASES)


def test_choice_planning_survives_shadowing_store_variables():
    store = {"next": "chapter_2", "sum": 0, "round": 1, "id": "hero", "max": 99, "any": None,
             "type": "fire", "open": False, "frozenset": None}
    plan = plan_for(CAPTIONED, lambda n, value: value, 1, extra_globals=store)
    assert plan["verdict"] == "reachable"
    assert plan["widget"].label == "Take the left path"
