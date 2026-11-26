"""Game callback replacement must not remove the shim's interaction observers."""
import ast

import pytest

from test_rewind_native_interactions import ENGINES, engine_method, session
from test_shim_static import parse_shim_python
from test_shim_static import load_shim_functions
from types import SimpleNamespace


@pytest.mark.parametrize("engine", ENGINES, ids=lambda item: item["version"])
@pytest.mark.parametrize("label_list", [False, True])
def test_next_native_interaction_repairs_callbacks_and_preserves_the_game(engine, label_list):
    ns, renpy, _, _ = session()
    config, seen = renpy.config, []
    config.periodic_callbacks, config.interact_callbacks = [], []
    if label_list:
        config.label_callbacks = []
    else:
        config.label_callback = None
    register = ns["_vnf_register_engine_callback"]
    periodic = lambda: seen.append("shim-periodic")
    interact = lambda: seen.append("shim-interact")
    focus = lambda: seen.append("invalidate-focus")
    label = lambda *args: seen.append("shim-label")
    register("periodic_callbacks", periodic)
    register("interact_callbacks", interact)
    register("interact_callbacks", focus, first=True)
    ns["_vnf_register_label_callback"](label)

    def game_label(*args):
        seen.append("game-label")

    def engine_interact(**kwargs):
        for callback in config.interact_callbacks:
            callback()
        for callback in config.periodic_callbacks:
            callback()
        if label_list:
            for callback in config.label_callbacks:
                callback("owned_chapter", False)
        else:
            config.label_callback("owned_chapter", False)
        return "native-result"

    renpy.game.interface.interact = engine_interact
    original = engine_method(engine, "interact", renpy, stack=[None], at_stack=[])
    wrapped = ns["_vnf_wrap_interact_rewind_hold"](original)
    for _ in range(2):
        config.periodic_callbacks = [lambda: seen.append("game-periodic")]
        config.interact_callbacks = [lambda: seen.append("game-interact")]
        if label_list:
            config.label_callbacks = [game_label]
        else:
            config.label_callback = game_label
        for _ in range(2):
            seen.clear()
            assert wrapped(type="screen") == "native-result"
            assert seen[0] == "invalidate-focus"
            assert sorted(seen) == sorted([
                "invalidate-focus", "shim-periodic", "shim-interact",
                "shim-label", "game-periodic", "game-interact", "game-label"])


def test_repaired_callback_lists_do_not_swallow_game_exceptions():
    ns, renpy, _, _ = session()
    renpy.config.interact_callbacks = []
    renpy.config.periodic_callbacks = []
    ns["_vnf_register_engine_callback"]("interact_callbacks", lambda: None)
    def game_callback():
        raise ValueError("game callback failed")
    renpy.config.interact_callbacks = [game_callback]
    def original(**kwargs):
        for callback in renpy.config.interact_callbacks:
            callback()
    with pytest.raises(ValueError, match="game callback failed"):
        ns["_vnf_wrap_interact_rewind_hold"](original)(type="screen")


CALLBACK_LISTS = {
    "periodic_callbacks", "interact_callbacks", "after_load_callbacks",
    "start_callbacks", "all_character_callbacks", "quit_callbacks", "overlay_functions",
}


def test_every_shim_callback_list_registration_is_repairable():
    calls = [node for node in ast.walk(parse_shim_python()) if isinstance(node, ast.Call)]
    direct = []
    for node in calls:
        if isinstance(node.func, ast.Attribute) and node.func.attr in {"append", "insert"}:
            owner = ast.unparse(node.func.value)
            if owner in {"renpy.config." + kind for kind in CALLBACK_LISTS}:
                direct.append((node.lineno, owner))
    assert direct == [], "Register through _vnf_register_engine_callback so list replacement can recover"


@pytest.mark.parametrize("engine", ENGINES, ids=lambda item: item["version"])
def test_actual_lifecycle_and_overlay_registrations_survive_list_replacement(engine):
    ns, renpy, _, _ = session()
    owned = {
        "_vnf_after_load_callback": "after_load_callbacks",
        "_vnf_start_callback": "start_callbacks",
        "_vnf_character_callback": "all_character_callbacks",
        "_vnf_quit_callback": "quit_callbacks",
        "_vnf_button_outline_overlay": "overlay_functions",
        "_vnf_overlay": "overlay_functions",
    }
    seen = []
    for kind in CALLBACK_LISTS:
        setattr(renpy.config, kind, [])
    for name in owned:
        ns[name] = lambda *args, _name=name, **kwargs: seen.append(_name)
    registrations = [node for node in ast.walk(parse_shim_python())
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id == "_vnf_register_engine_callback" and len(node.args) >= 2
        and isinstance(node.args[1], ast.Name) and node.args[1].id in owned]
    assert {node.args[1].id for node in registrations} == set(owned)
    # Execute the shim's actual installation expressions, not an invented
    # registration in the fixture. Removing any one breaks this contract.
    for node in registrations:
        assert node.args[0].value == owned[node.args[1].id]
        exec(compile(ast.fix_missing_locations(ast.Module(
            body=[ast.Expr(value=node)], type_ignores=[])), "<shim-install>", "exec"), ns)
    kinds = sorted(set(owned.values()))
    def interact(**kwargs):
        for kind in kinds:
            for callback in getattr(renpy.config, kind):
                callback()
        return "native-result"
    renpy.game.interface.interact = interact
    wrapped = ns["_vnf_wrap_interact_rewind_hold"](
        engine_method(engine, "interact", renpy, stack=[None], at_stack=[]))
    for _ in range(2):
        for kind in kinds:
            setattr(renpy.config, kind, [lambda _kind=kind: seen.append("game-" + _kind)])
        for _ in range(2):
            seen.clear()
            assert wrapped(type="screen") == "native-result"
            assert sorted(seen) == sorted(list(owned) + ["game-" + kind for kind in kinds])


def test_utter_restart_replaces_callbacks_before_any_new_registration():
    """The runtime module survives; each store and config list is recreated."""
    module = parse_shim_python()
    resets = [node for node in module.body if isinstance(node, ast.Assign)
              and any(isinstance(target, ast.Attribute)
                      and ast.unparse(target) == "_vnf_runtime.engine_callbacks"
                      for target in node.targets)]
    assert len(resets) == 1
    registrations = [node for node in module.body if isinstance(node, ast.Expr)
                     and isinstance(node.value, ast.Call)
                     and ast.unparse(node.value.func) == "_vnf_register_engine_callback"]
    assert registrations
    assert resets[0].lineno < min(node.lineno for node in registrations)
    reset = compile(ast.Module(body=resets, type_ignores=[]), "<shim-init>", "exec")
    runtime = SimpleNamespace()
    renpy = SimpleNamespace(config=SimpleNamespace())
    seen = []
    old_store = None
    for generation in range(3):
        if old_store is not None:
            old_store.clear()  # reload_all resets the previous store dictionary.
        renpy.config.periodic_callbacks = []
        renpy.config.interact_callbacks = []
        store = load_shim_functions(
            "_vnf_register_engine_callback", "_vnf_reassert_engine_callbacks",
            namespace=dict(_vnf_runtime=runtime, renpy=renpy,
                           _VNF_NATIVE_DICT_TYPE=dict, _VNF_NATIVE_LIST_TYPE=list,
                           _vnf_reassert_label_callbacks=lambda: None,
                           generation=generation, seen=seen))
        exec(reset, store)
        exec("def tick():\n    seen.append(generation)\n", store)
        store["_vnf_register_engine_callback"]("periodic_callbacks", store["tick"])
        # A game replacing the list still gets the current incarnation repaired.
        renpy.config.periodic_callbacks = []
        store["_vnf_reassert_engine_callbacks"]()
        assert len(renpy.config.periodic_callbacks) == 1
        renpy.config.periodic_callbacks[0]()
        old_store = store
    assert seen == [0, 1, 2]
