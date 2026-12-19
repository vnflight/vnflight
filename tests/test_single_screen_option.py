"""Only an unopposed, stable, non-timed story exit can run automatically."""
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions


def option_screen():
    row = dict(id="path", source="button", type="choice", screen="story", display_label="Path",
               binding_revision=3, binding_support="snapshot")
    nav = dict(id="nav", source="button", type="nav")
    runtime = NS(timeline_serial=2, rewind_hold=None, _vnf_decision_point_ids={},
                 _vnf_interaction_raw_refs={"path": (None, "Return", "Path", "story", (), False)},
                 _vnf_pending_click=None)
    player = NS(auto_skip_single_choice=True, allow_user_override=False, post_action_delay=.2)
    surface = dict(interactions=[row, nav], actions=[], had_choice_context=False,
                   publication_refused=False, choices_covered=False, visibility_changed=False)
    clock = [0]
    queued = []
    ns = load_shim_functions("_vnf_single_screen_option", "_vnf_screen_option_tick", namespace=dict(
        vnf_player=player, _vnf_runtime=runtime, _vnf_current_interaction=lambda: 7,
        _vnf_ending_edges_open=set(), _vnf_auto_skip_predicate_allows=lambda label: True,
        _vnf_autoskip=NS(resolve_value=None, pause_reasons=[]), _vnf_pending_command_box=[None],
        _vnf_prompt_screen_tags=lambda screens, modal: ["story"], _vnf_button_alternate=lambda *a: None,
        _vnf_button_event_overridden=lambda w: False,
        _vnf_action_ends_interaction=lambda a: a == "Return", _vnf_external_action_urls=lambda a: [],
        _vnf_interaction_owner=lambda: dict(called_screen="story"), _vnf_drawn_game_timer=lambda: False,
        _vnf_timed_metadata=lambda: None, _vnf_in_replay=lambda: False,
        _vnf_native_pending=lambda: False, _vnf_is_autoskip_loop=lambda s: False,
        _vnf_time_monotonic=lambda: clock[0], renpy=NS(restart_interaction=lambda: None)))
    ns["_vnf_in_engine_startup"] = lambda: False
    ns["_vnf_categorize_action"] = lambda b: "info"
    ns["_vnf_cmd_act_button"] = lambda row, args, screen_option: queued.append(screen_option)

    def tick(verify=None, **kw):
        return ns["_vnf_screen_option_tick"](surface, [], kw.get("inputs"), kw.get("blocked"), verify, kw.get("snapshot"))
    return ns, surface, clock, queued, tick


@pytest.mark.parametrize("reason", [
    "disabled", "alternative", "competing", "title", "modal", "confirmation_screen",
    "input", "timer", "countdown", "hold", "manual", "ending", "off", "loop", "hud", "new_binding",
    "action_none", "custom_event", "modal_window", "splash",
])
def test_recheck_sole_exit_before_and_after_queueing(reason):
    ns, surface, clock, queued, tick = option_screen()
    assert tick(inputs=[dict(kind="bar", destination="scroll"),
                        dict(kind="bar", destination="display", _player_usable=False)]) and not queued
    clock[0] += 1
    assert tick()
    key, = queued
    assert tick(key)
    kw = {}
    row = surface["interactions"][0]
    if reason == "disabled":
        row["disabled"] = True
    elif reason in ("alternative", "competing"):
        surface["interactions"].append(dict(row, id="other", disabled=reason == "alternative"))
    elif reason == "action_none":
        surface["actions"].append(dict(screen="story", source="button", label="Locked", actions=["none"], is_disabled=True))
    elif reason == "custom_event":
        ns["_vnf_button_event_overridden"] = lambda w: True
    elif reason == "modal_window":
        kw["snapshot"] = NS()
        ns["_vnf_pointer_snapshot"] = lambda snapshot: {"cuts": [9]}
    elif reason == "splash":
        ns["_vnf_in_engine_startup"] = lambda: True
    elif reason == "title":
        kw["blocked"] = True
    elif reason in ("modal", "confirmation_screen"):
        ns["_vnf_interaction_owner"] = lambda: {reason: True}
    elif reason == "input":
        kw["inputs"] = [{"kind": "input"}]
    elif reason == "timer":
        ns["_vnf_drawn_game_timer"] = lambda: True
    elif reason == "countdown":
        ns["_vnf_timed_metadata"] = lambda: {"held": True}
    elif reason == "hold":
        ns["_vnf_runtime"].rewind_hold = {"id": 1}
    elif reason == "manual":
        ns["_vnf_auto_skip_predicate_allows"] = lambda s: False
    elif reason == "ending":
        ns["_vnf_ending_edges_open"].add("end")
    elif reason == "off":
        ns["vnf_player"].auto_skip_single_choice = False
    elif reason == "loop":
        ns["_vnf_is_autoskip_loop"] = lambda s: True
    elif reason == "hud":
        ns["_vnf_prompt_screen_tags"] = lambda *a: []
    else:
        row["binding_revision"] += 1
    assert not tick(key, **kw)
    assert not tick(**kw)
    assert queued == [key]


@pytest.mark.parametrize("kind", ["custom", "bar", "drag", "focus", "mouse", "layout"])
def test_other_displayable_vetoes_both_automatic_choice_paths(kind):
    from test_input_discovery import environment, Bar, Drag, publish
    ns = environment()
    class Puzzle:
        def event(self, *args):
            pytest.fail("event handler invoked during discovery")
    class MouseArea:
        pass
    class Focusable:
        def __init__(self):
            self.focusable = True
    ns["renpy"].display.behavior.MouseArea = MouseArea
    widget = dict(custom=Puzzle(), bar=type("B", (Bar,), {})(),
                  drag=type("D", (Drag,), {})(), focus=Focusable(),
                  mouse=MouseArea(), layout=NS(focusable=False))[kind]
    data, _ = publish(ns, widget)
    load_shim_functions("_vnf_autoskip_other_controls", namespace=ns)
    assert ns["_vnf_autoskip_other_controls"]([data], (10,), None) == (kind != "layout")
    option, surface, *_ = option_screen()
    assert bool(option["_vnf_single_screen_option"](surface, [data], [])) == (kind == "layout")


def test_disabled_alternative_on_a_different_screen_keeps_manual_control():
    ns, surface, *_ = option_screen()
    surface["actions"].append(dict(screen="alternative", source="button", label="Locked",
                                   actions=["none"], is_disabled=True))
    assert ns["_vnf_single_screen_option"](surface, [], []) is None


@pytest.mark.parametrize("tag,blocked", [("quick_menu", False), ("hud", False), ("puzzle", True)])
def test_hover_only_native_chrome_and_rebuilt_screen(tag, blocked):
    from test_input_discovery import environment
    ns = environment()
    class MouseArea:
        pass
    ns["renpy"].display.behavior.MouseArea = MouseArea
    ns = load_shim_functions("_vnf_apply_screen_transforms", "_vnf_copy_transform_data", namespace=ns)
    ns["_vnf_screen_transforms"] = [(1, lambda screens: [{"_tag": tag}])]
    for action in (None, "clicked", "hovered", "unhovered"):
        area = MouseArea()
        if action:
            setattr(area, action, lambda: pytest.fail("must not run actions during discovery"))
        row = dict(_tag=tag, texts=[], choices=[], value_map={}, buttons=[], _discover_inputs=True)
        ns["_vnf_walk_screen"](area, row)
        assert bool(row.get("_other_interactive")) == (blocked or action is not None), action
        transformed, = ns["_vnf_apply_screen_transforms"]([row])
        assert bool(transformed.get("_other_interactive")) == (blocked or action is not None), action
