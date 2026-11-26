"""A parked pointer in a scaled window is not user activity.

set_mouse_pos takes virtual coordinates; raw pygame positions are window pixels.
The tracker reads the pointer through the draw object, in virtual coordinates.
"""
import ast
import types

from test_shim_static import parse_shim_python


def tracker(pointer):
    node = next(node for node in parse_shim_python().body
                if isinstance(node, ast.ClassDef) and node.name == "_VNFMouseTracker")
    ns = {
        "_VNF_NATIVE_OBJECT_TYPE": object,
        "vnf_player": types.SimpleNamespace(move_host_pointer=True),
        "_vnf_exception": types.SimpleNamespace(exception_flag=False),
        "renpy": types.SimpleNamespace(
            game=types.SimpleNamespace(after_rollback=False),
            display=types.SimpleNamespace(draw=types.SimpleNamespace(get_mouse_pos=lambda: pointer[0]))),
    }
    exec(compile(ast.Module(body=[node], type_ignores=[]), "<tracker>", "exec"), ns)
    return ns["_VNFMouseTracker"]()


def test_parked_pointer_in_a_scaled_window_is_not_user_activity():
    pointer = [(640, 360)]  # virtual; the window may be 1920x1080
    mouse = tracker(pointer)
    mouse.parked(640, 360)
    assert mouse.is_user_active() is False
    pointer[0] = (900, 500)
    assert mouse.is_user_active() is True


def test_first_observation_is_a_baseline_not_drift():
    pointer = [(700, 500)]
    mouse = tracker(pointer)
    assert mouse.is_user_active() is False
    assert (mouse.park_x, mouse.park_y) == (700, 500)
