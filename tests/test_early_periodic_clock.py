"""Init-time error screens can tick before the late clock alias exists."""
import ast
from copy import deepcopy
import inspect
from types import SimpleNamespace
from test_shim_static import load_shim_functions, parse_shim_python


def test_periodic_throttle_uses_clock_available_during_early_init():
    now, wall, calls, callbacks = [0.0], [100.0], [], []
    ns = load_shim_functions("_register_periodic", "_vnf_clock", namespace={
        "renpy": SimpleNamespace(config=SimpleNamespace(periodic_callbacks=callbacks)),
        "_vnf_time_module": SimpleNamespace(time=lambda: wall[0]),
        "_vnf_elapsed_time": lambda: now[0],
        "_vnf_safe_periodic": lambda callback: callback,
        "_vnf_guard_hook": lambda callback: callback,
    })
    ns["_vnf_safe_periodic"] = lambda callback: callback
    ns["_vnf_guard_hook"] = lambda callback: callback
    ns.pop("_vnf_time", None)
    ns["_register_periodic"](lambda: calls.append(now[0]), 1.0)
    callbacks[0]()
    now[0] = 0.5
    callbacks[0]()
    now[0] = 1.0
    callbacks[0]()
    assert calls == [0.0, 1.0]
    wall[0] -= 3600
    callbacks[0]()
    wall[0] += 7200
    callbacks[0]()
    assert calls == [0.0, 1.0]
    now[0] = 2.0
    callbacks[0]()
    assert calls == [0.0, 1.0, 2.0]


def test_periodic_clock_prefers_elapsed_time_over_wall_clock():
    elapsed, wall, calls, callbacks = [4.0], [100.0], [], []
    ns = load_shim_functions('_register_periodic', '_vnf_clock', namespace={
        'renpy': SimpleNamespace(config=SimpleNamespace(periodic_callbacks=callbacks)),
        '_vnf_time_module': SimpleNamespace(monotonic=lambda: elapsed[0], time=lambda: wall[0]),
        '_vnf_elapsed_time': lambda: elapsed[0],
        '_vnf_safe_periodic': lambda callback: callback,
        '_vnf_guard_hook': lambda callback: callback,
    })
    ns['_vnf_guard_hook'] = lambda callback: callback
    ns['_register_periodic'](lambda: calls.append(elapsed[0]), 1.0)
    callbacks[0]()
    wall[0] -= 3600
    elapsed[0] += 1
    callbacks[0]()
    assert calls == [4.0, 5.0]


def test_periodic_throttle_state_is_not_part_of_engine_rollback():
    class RevertableList(list):
        pass

    class EngineLiterals(ast.NodeTransformer):
        def visit_List(self, node):
            self.generic_visit(node)
            return ast.copy_location(ast.Call(
                func=ast.Name(id="RevertableList", ctx=ast.Load()),
                args=[ast.Tuple(elts=node.elts, ctx=ast.Load())], keywords=[]), node)

    callbacks = []
    ns = dict(renpy=SimpleNamespace(config=SimpleNamespace(periodic_callbacks=callbacks)),
              _vnf_install_hook=lambda fn, **kw: fn, _vnf_clock=lambda: 4,
              _vnf_register_engine_callback=lambda name, fn: callbacks.append(fn),
              _VNF_NATIVE_LIST_TYPE=list, RevertableList=RevertableList)
    node = deepcopy(next(n for n in parse_shim_python().body
                         if isinstance(n, ast.FunctionDef) and n.name == "_register_periodic"))
    node = EngineLiterals().visit(node)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])),
                 "<engine-list-literals>", "exec"), ns)
    ns["_register_periodic"](lambda: None, 1)
    retained = inspect.getclosurevars(callbacks[0]).nonlocals["_last_run"]
    callbacks[0]()
    assert type(retained) is list and retained == [4]
