"""Native pause timeouts wait for decision widgets, not permanent HUD chrome."""
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from test_modal_reachability import engine
from test_shim_static import exec_shim_nodes, shim_nodes

ENGINES = json.loads((Path(__file__).parent / "fixtures/engine_pause_event.json").read_text())


@pytest.mark.parametrize("version", ENGINES)
@pytest.mark.parametrize("source", ["shim_limit", "external_instant", "script", "music", "fast_forward"])
@pytest.mark.parametrize("screen", ["map", "quick_menu"])
def test_native_timer_only_waits_for_game_decisions(version, source, screen):
    e = engine()
    exec_shim_nodes(shim_nodes("_vnf_pause_has_decision", "_vnf_wrap_paced_pause_event"), e.ns)
    root = e.add(screen, label="Travel" if screen == "map" else "Journal")
    timeouts = []
    renpy = e.ns["renpy"]
    renpy.game.interface = NS(timeout=timeouts.append, drawn_since=lambda t: True, force_redraw=False)
    renpy.display.core = NS(TIMEEVENT=999)
    native = dict(renpy=renpy)
    exec(ENGINES[version]["source"], native)
    widget = NS(delay=5, result=True, modal=False, self_voicing=False, voice=False)
    record = dict(context=renpy.game.context(), source=source)
    if source in ("shim_limit", "external_instant", "fast_forward"):
        record["paced_behavior"] = widget
    e.ns["_vnf_runtime"].pause_scopes = [record]
    wrapped = e.ns["_vnf_wrap_paced_pause_event"](native["event"])
    held = screen == "map" and source in ("shim_limit", "external_instant", "fast_forward")
    assert wrapped(widget, NS(type=999, modal=False), 0, 0, 6) is (None if held else True)
    assert timeouts == ([.05] if held else [])
    assert record.get("held_for_decision", False) is held
    assert e.ns["_vnf_playback_status"]()["pause_reason"] == ("decision_controls" if held else None)
    # A screen that stopped accepting input must not leave a permanent hold.
    root.child.is_sensitive = lambda: False
    assert wrapped(widget, NS(type=999, modal=False), 0, 0, 6) is True
    assert not record.get("held_for_decision", False)


def test_pause_uses_adapter_categories_from_the_same_complete_screen_set():
    e = engine()
    exec_shim_nodes(shim_nodes("_vnf_pause_has_decision"), e.ns)
    e.add("owned_hud", label="Journal")
    e.add("owned_status", label="Status")
    seen = []

    def categorize(screens):
        seen.append([screen["_tag"] for screen in screens])
        for screen in screens:
            for row in screen["buttons"]:
                row["_category"] = "navigation"
        return screens

    e.ns["_vnf_screen_transforms"].append((0, categorize))
    assert not e.ns["_vnf_pause_has_decision"]()
    assert seen == [["owned_hud", "owned_status"]]


@pytest.mark.parametrize("version", ENGINES)
def test_failed_discovery_holds_without_claiming_a_decision_exists(version):
    e = engine()
    exec_shim_nodes(shim_nodes("_vnf_pause_has_decision", "_vnf_wrap_paced_pause_event"), e.ns)
    discover = e.ns["_vnf_pause_has_decision"]
    def unavailable():
        raise ValueError("owned discovery failure")
    e.ns["_vnf_pause_has_decision"] = unavailable
    renpy = e.ns["renpy"]
    timeouts = []
    renpy.game.interface = NS(timeout=timeouts.append, drawn_since=lambda t: True, force_redraw=False)
    renpy.display.core = NS(TIMEEVENT=999)
    native = dict(renpy=renpy)
    exec(ENGINES[version]["source"], native)
    widget = NS(delay=5, result=True, modal=False, self_voicing=False, voice=False)
    record = dict(context=renpy.game.context(), source="shim_limit", paced_behavior=widget)
    e.ns["_vnf_runtime"].pause_scopes = [record]
    wrapped = e.ns["_vnf_wrap_paced_pause_event"](native["event"])
    assert wrapped(widget, NS(type=999, modal=False), 0, 0, 6) is None
    assert record["decision_present"] is None and record["held_for_decision"]
    assert e.ns["_vnf_playback_status"]()["pause_reason"] == "decision_unverified"
    e.ns["_vnf_pause_has_decision"] = discover
    assert wrapped(widget, NS(type=999, modal=False), 0, 0, 6) is True
    assert record["decision_present"] is False and not record["held_for_decision"]
    assert e.ns["_vnf_playback_status"]()["pause_reason"] is None


@pytest.mark.parametrize("version", ENGINES)
def test_native_bare_pause_releases_with_an_actual_discovered_keymap(version):
    from test_input_discovery import Keymap
    e = engine()
    exec_shim_nodes(shim_nodes("_vnf_pause_has_decision", "_vnf_wrap_paced_pause_event"), e.ns)
    root = e.add("owned_keys")
    root.children = [Keymap()]
    root.child = root.children[0]
    e.ns["_vnf_runtime"].input_discovery_types = {id(Keymap): (Keymap, "Keymap")}
    data = dict(texts=[], choices=[], value_map={}, buttons=[], _discover_inputs=True)
    e.ns["_vnf_walk_screen"](root, data)
    assert [row["kind"] for row in data["_input_controls"]] == ["key"]
    renpy = e.ns["renpy"]
    timeouts = []
    renpy.game.interface = NS(timeout=timeouts.append, drawn_since=lambda t: True, force_redraw=False)
    renpy.display.core = NS(TIMEEVENT=999)
    native = dict(renpy=renpy)
    exec(ENGINES[version]["source"], native)
    widget = NS(delay=5, result=True, modal=False, self_voicing=False, voice=False)
    e.ns["_vnf_runtime"].pause_scopes = [dict(
        context=renpy.game.context(), source="shim_limit", paced_behavior=widget)]
    wrapped = e.ns["_vnf_wrap_paced_pause_event"](native["event"])
    assert wrapped(widget, NS(type=999, modal=False), 0, 0, 6) is True
    assert timeouts == []


@pytest.mark.parametrize("kind", ["mouse", "creator", "focus"])
def test_uncategorized_event_area_does_not_turn_a_pause_into_a_decision(kind):
    e = engine()
    exec_shim_nodes(shim_nodes("_vnf_pause_has_decision"), e.ns)
    class MouseArea:
        pass
    class Creator:
        def event(self, *args):
            pytest.fail("must not call event")
    class Focusable:
        focusable = True
    e.ns["renpy"].display.behavior.MouseArea = MouseArea
    root = e.add("quick_menu", label="Journal")
    root.child = dict(mouse=MouseArea(), creator=Creator(), focus=Focusable())[kind]
    root.children = [root.child]
    assert e.ns["_vnf_pause_has_decision"]() is False
    e.add("map", label="Travel")
    assert e.ns["_vnf_pause_has_decision"]() is True
