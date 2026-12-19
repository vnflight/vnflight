"""Shim behaviour fixes: auto-forward wake, wire numbers, menu surfaces, choice points, gaps."""
from types import SimpleNamespace as NS

from test_shim_static import load_shim_functions


def afm_session(prefs):
    restarts = []
    game = NS(preferences=prefs, persistent=NS(_vnf_stashed_prefs=None, _vnf_applied_prefs=None))
    ns = load_shim_functions(
        "_vnf_pref_player_changed", "_vnf_pref_apply", "_vnf_pref_claim", "_vnf_pref_release",
        "_vnf_pref_sync_auto_advance", "_vnf_stash_pref", "_vnf_unstash_pref", "_vnf_native_afm_plays",
        namespace=dict(
            renpy=NS(game=game, restart_interaction=lambda: restarts.append(True), config=NS(afm_characters=250)),
            _vnf_runtime=NS(preference_claims={}, rewind_hold=None, _vnf_auto_advance_active=True),
            vnf_player=NS(enabled=True, auto_advance=True, allow_user_override=True),
            _VNF_NATIVE_DICT_TYPE=dict, _vnf_effective_dialogue_advance_mode=lambda: "afm",
            _vnf_compute_afm_time=lambda: 6, _vnf_log=lambda *a: None))
    return ns, restarts


def test_explicit_resume_wakes_a_line_when_only_the_speed_was_off():
    prefs = NS(afm_enable=False, afm_time=15, afm_after_click=False)
    ns, restarts = afm_session(prefs)
    sync = ns["_vnf_pref_sync_auto_advance"]
    sync(explicit=True)
    assert restarts == [True]
    prefs.afm_time = 0  # Slider-only game: afm_enable stays True, auto-forward is off.
    sync()
    del restarts[:]
    sync(explicit=True)
    assert (prefs.afm_enable, prefs.afm_time) == (True, 6)
    assert restarts == [True]  # The idle line is woken so auto-forward schedules it.
    sync(explicit=True)
    assert restarts == [True]  # Already playing: no further restart.


def test_drag_readback_leaves_out_positions_the_bridge_schema_refuses():
    from test_drag_snap_readback import readback
    from vnflight.shim_schema import drag_result_error

    result = readback(NS(x=1e300, y=300, target_x=None, target_y=None, target_at_delay=0, snapping=False))
    assert "final_position" not in result and result["readback_status"] == "unavailable"
    assert result["initial_position"] == [100, 100]
    assert drag_result_error(result, readback=True) is None


def test_rendered_menu_evidence_runs_no_game_equality():
    calls = []

    class Answer:
        def __eq__(self, other):
            calls.append(other)
            return True

        __hash__ = object.__hash__

    class ChoiceReturn:
        def __init__(self, value):
            self.value = value

    ns = load_shim_functions("_vnf_menu_rendered_buttons", namespace={"renpy": NS()})
    picked, other = Answer(), Answer()
    buttons = [dict(screen="choice", _action_obj=ChoiceReturn(picked)),
               dict(screen="hud", _action_obj=ChoiceReturn(Answer()))]
    rendered = ns["_vnf_menu_rendered_buttons"](dict(buttons=buttons), dict(value_map={1: picked, 2: other}))
    assert rendered == buttons[:1] and not calls


def test_a_top_level_info_block_cannot_take_a_built_in_blocks_name():
    from test_shim_info_blocks import registry

    ns, logs = registry()
    register = ns["_vnf_register_info_block"]
    assert not register("bag", "Inventory", keys=["_bag"])
    assert not register("vitals", "Stats (character)", keys=["_hp"])
    assert register("skills", "Stats", parent="STATUS", keys=["_skill"]) is True  # Not a sibling.
    assert register("STATS", "Attributes") is True  # The built-in renamed itself ...
    assert register("vitals", "Stats", keys=["_hp"]) is True  # ... so its old name is free.
    assert register("STATUS", "Status") is True


def test_a_declared_decision_clicked_over_a_menu_records_its_choice_point():
    """A chooser's Done shown over a hidden menu: the click, not the menu, made the decision."""
    from test_modal_reachability import controls
    from test_target_hover_activation import setup

    from test_shim_static import exec_shim_nodes, shim_nodes

    p = setup("7.5.2")
    ns = p.ns
    exec_shim_nodes(shim_nodes("_vnf_row_records_choice", "_vnf_is_choice_row"), ns)
    recorded = []
    ns["_vnf_record_choice_rollback_point"] = lambda: recorded.append(True)
    p.owner.child.action = p.sdk.Return("done")
    p.owner.child.hovered = None
    iid = next(iid for label, iid in controls(p.e.publish()) if label == "Sword")
    ns["_vnf_runtime"]._vnf_decision_point_ids = [iid]
    ns["_vnf_current_menu_context"][0] = dict(value_map={1: "hidden"}, interacting=True)
    ns["_vnf_cmd_act"]("act", dict(id=iid, nonce="target-hover"))
    for _ in range(3):
        p.frame()
        try:
            ns["_vnf_execute_native_action_once"]()
        except p.end:
            break
    assert p.ending() and p.ending()[0]["success"] is True, p.e.p.events
    assert recorded == [True]


def test_a_click_and_its_menu_recording_the_same_pick_keep_one_choice_point():
    from test_rollback_landing import choice_session

    ns, _, _, _, _ = choice_session(["earlier"], current="menu-statement")
    record = ns["_vnf_record_choice_rollback_point"]
    record()  # The click's report.
    ns["_vnf_note_choice_rollback_point"](2)  # The menu's own completion.
    assert ns["_vnf_runtime"].menu_rollback_points == ["earlier", "menu-statement"]


def test_consecutive_fast_skip_notes_coalesce_and_a_reload_keeps_the_count():
    import ast
    import os
    import threading
    import time
    import uuid

    from test_shim_static import exec_shim_nodes, parse_shim_python

    node = next(n for n in parse_shim_python().body
                if isinstance(n, ast.ClassDef) and n.name == "VNFBridgeClient")
    ns = {"os": os, "threading": threading, "time": time, "uuid": uuid,
          "dict": type("RevertableDict", (dict,), {}), "_vnf_log": lambda line: None,
          "_vnf_runtime": NS(timeline_serial=7)}
    exec_shim_nodes([node], ns)
    gate = threading.Event()
    clients = []
    try:
        client = ns["VNFBridgeClient"](NS(enabled=True))
        client.slot_id = 1
        clients.append(client)
        client._post = lambda path, data, timeout=2, **kw: gate.wait(10) and {"seq": 1}
        client._queue_post("/event", {"type": "screen_content", "texts": ["x"], "timeline_serial": 7})
        time.sleep(0.3)  # In flight against a stalled bridge.
        for count in (2, 3):
            for _ in range(count):
                client.note_fast_skipped_line()
            client._fast_skipped_lines and client._queue_post(
                "/event", {"type": "game_resumed", "timeline_serial": 7})
        gaps = [item["data"] for item in client._outbox if item["data"].get("type") == "delivery_gap"]
        assert len(gaps) == 2  # Separated by the boundary that ended each run.
        tail = client._outbox[-1]
        client._outbox.remove(tail)  # Nothing queued since the last note:
        client.note_fast_skipped_line()
        client._queue_post("/event", {"type": "game_resumed", "timeline_serial": 7})
        assert client._outbox[-2]["data"]["count"] == 4  # ... the notes coalesce.
        successor = ns["VNFBridgeClient"](NS(enabled=True))
        clients.append(successor)
        client.note_fast_skipped_line()
        successor._adopt_predecessor_story(client)
        assert successor._fast_skipped_lines == 1 and client._fast_skipped_lines == 0
    finally:
        gate.set()
        for client in clients:
            client._closed = True
            for condition in (client._outbox_condition, client._screenshot_outbox_condition):
                with condition:
                    condition.notify_all()


def test_a_resumed_parent_menu_can_click_its_own_buttons_again():
    from test_decision_resync_parent import _resume_ns
    from test_shim_static import exec_shim_nodes, shim_nodes

    menu = {'req_kwargs': {'choices': [], 'interactions': [], 'screen_buttons': []},
            'value_map': {1: 'a'}, 'choices': [], 'req_id': 'parent', 'wrapper_req': [None]}
    ns, published, current = _resume_ns(menu)
    stubs = {name: ns[name] for name in ('_vnf_publish_request', '_vnf_set_active_choice_request',
                                         '_vnf_observe_rollback_resume')}
    exec_shim_nodes(shim_nodes('_vnf_suspended_menu_state'), ns)
    ns.update(stubs)
    rt = ns['_vnf_runtime']
    parent_row = dict(id='parent-map', source='button', display_label='Map')
    rt._vnf_current_interactions, rt._vnf_decision_point_ids = [parent_row], {}
    rt._vnf_interaction_aliases, rt._vnf_interaction_raw_refs = {'map': ['parent-map']}, {'parent-map': 'map-ref'}
    rt.action_binding_rows = {'parent-map': 'map-binding'}
    outer = rt.suspended_menus[0][0]
    outer.update(ns['_vnf_suspended_menu_state'](True, outer['context'], 7, menu))
    # The nested menu's own surface replaces the parent's.
    rt._vnf_current_interactions = [dict(id='child-yes')]
    rt._vnf_interaction_aliases, rt._vnf_interaction_raw_refs = {'yes': ['child-yes']}, {'child-yes': 'yes-ref'}
    rt.action_binding_rows = {'child-yes': 'yes-binding'}
    ns['_vnf_resume_parent_menu']()
    assert rt._vnf_current_interactions == [parent_row]
    assert rt._vnf_interaction_raw_refs == {'parent-map': 'map-ref'}
    assert rt._vnf_interaction_aliases == {'map': ['parent-map']}
    assert rt.action_binding_rows == {'parent-map': 'map-binding'}
