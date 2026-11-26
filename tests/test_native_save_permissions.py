"""Menu navigation is not the SDK's permission check for direct file actions."""
from types import SimpleNamespace as NS

import pytest

from engine_inventory import sdk_fact
from test_nativeop_load_traces import load_pipeline
from test_save_path_budget import save_system


SDKS = ("6.99.4", "7.4.11", "7.5.2", "8.0.3", "8.2.3", "8.5.2")


def native_sensitive(version, action, *, main_menu=False, replay=None,
                     page="1", save=True, can_load=True, menu_enable=None):
    """Execute the SDK method, not a copy of its permission conditions."""
    filename = "00action_menu.rpy" if action == "ShowMenu" else "00action_file.rpy"
    source = sdk_fact(version, "common/" + filename + ':' + action + '.get_sensitive')
    config = NS(save=save, show_menu_enable=menu_enable or {})
    store = NS(_game_menu_screen=None)
    namespace = dict(config=config, store=store, main_menu=main_menu, _in_replay=replay,
                     persistent=NS(_file_page=page),
                     renpy=NS(can_load=lambda _: can_load),
                     __slotname=lambda *args: "1-checkpoint")
    exec(compile(source, "SDK " + version, "exec"), namespace)
    return lambda screen=None: namespace["get_sensitive"](
        NS(page=page, name="checkpoint", slot=True, screen=screen))


@pytest.mark.parametrize("version", SDKS)
@pytest.mark.parametrize("operation", ["save", "load"])
@pytest.mark.parametrize("navigation", ["disabled_entries", "no_default_menu"])
def test_menu_navigation_does_not_disable_native_or_shim_file_action(version, operation, navigation):
    menu_enable = {"save": "False", "load": "False"} if navigation == "disabled_entries" else {}
    if navigation == "disabled_entries":
        assert native_sensitive(version, "ShowMenu", menu_enable=menu_enable)(operation) is False
    # _game_menu_screen is None in either case. Every supported SDK still
    # permits FileSave/FileLoad, also used by its QuickSave/QuickLoad actions.
    assert native_sensitive(version, "File" + operation.title(), menu_enable=menu_enable)() is True
    if operation == "save":
        system = save_system()
        renpy = system.ns["renpy"]
        renpy.config.show_menu_enable = menu_enable
        renpy.store._game_menu_screen = None
        assert system.save(slot="checkpoint")["success"] is True
        assert len(system.calls) == 1
    else:
        ns, events, _, _, _, calls, begin = load_pipeline()
        ns["renpy"].config.show_menu_enable = menu_enable
        ns["renpy"].store._game_menu_screen = None
        begin()
        assert calls == [("load", "1-checkpoint")]
        assert events[0]["success"] is True


@pytest.mark.parametrize("version", SDKS)
@pytest.mark.parametrize("restriction", ["main_menu", "replay", "auto_page"])
def test_native_file_save_has_its_own_restrictions(version, restriction):
    args = {"main_menu": True} if restriction == "main_menu" else (
        {"replay": "owned-replay"} if restriction == "replay" else {"page": "auto"})
    assert native_sensitive(version, "FileSave", **args)() is False


@pytest.mark.parametrize("version", SDKS)
@pytest.mark.parametrize("restriction", [{"replay": "owned-replay"}, {"can_load": False}])
def test_native_file_load_has_its_own_restrictions(version, restriction):
    assert native_sensitive(version, "FileLoad", **restriction)() is False


@pytest.mark.parametrize("version", ["8.2.3", "8.5.2"])
def test_native_save_switch_is_a_file_permission(version):
    assert native_sensitive(version, "FileSave", save=False)() is False


@pytest.mark.parametrize("restriction", ["main_menu", "replay", "save_disabled"])
def test_shim_file_permission_refusal_does_not_write(restriction):
    system = save_system()
    renpy = system.ns["renpy"]
    if restriction == "main_menu":
        renpy.store.main_menu = True
    elif restriction == "replay":
        renpy.store._in_replay = "owned-replay"
    else:
        renpy.config.save = False
    assert system.save(slot="checkpoint")["success"] is False
    assert system.calls == []


def test_shim_load_refuses_replay_before_touching_save_metadata():
    ns, events, _, _, _, calls, _ = load_pipeline()
    ns["renpy"].store._in_replay = "owned-replay"
    ns["renpy"].loadsave.list_slots = lambda: pytest.fail("Refused load inspected save files")
    result = ns["_vnf_cmd_load"]("load", dict(slot="checkpoint"))
    assert result["success"] is False
    assert result["reason"] == "load_blocked_in_replay"
    assert calls == [] and events == []
