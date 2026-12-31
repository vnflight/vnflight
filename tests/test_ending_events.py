"""Ending events (design v3.1).

Lifecycle facts change the stream; `ending` rows are information only;
progress is the only stored state. The shim's inferred-ending heuristic keeps
small counters and nothing else.
"""
from types import SimpleNamespace as NS

import pytest

from in_memory_bridge_transport import SimulatedTransportClock
from test_shim_static import load_shim_functions
from vnflight import (
    act_settle,
    bridge as bridge_mod,
    client as client_mod,
    handlers as handlers_mod,
    presentation_lane,
    settle,
)
from vnflight.bridge import GameState
from vnflight.format import build_wait_data, format_wait_text


@pytest.fixture(autouse=True)
def _virtual_ending_clock(monkeypatch):
    from clock_helpers import FULL_HOST_CLOCK_MODULES, install_clock

    return install_clock(monkeypatch, SimulatedTransportClock(), FULL_HOST_CLOCK_MODULES)


def _types(gs, since=0):
    return [row.get("type") for row in gs.get_state(since=since)["transcript"]]


def _played(gs):
    gs.push_event({"type": "game_started"})
    gs.push_event({"type": "context", "context": "in_game"})
    gs.push_event({"type": "dialogue", "character": "A", "text": "Hello.", "main_menu_context": False})


# ---------------------------------------------------------------- bridge

def test_gameplay_confirmed_precedes_the_first_gameplay_line_after_a_start():
    gs = GameState()
    _played(gs)
    rows = gs.get_state()["transcript"]
    kinds = [row["type"] for row in rows]
    assert kinds.index("gameplay_confirmed") == kinds.index("dialogue") - 1
    assert kinds.count("gameplay_confirmed") == 1
    gs.push_event({"type": "dialogue", "character": "A", "text": "Again.", "main_menu_context": False})
    assert _types(gs).count("gameplay_confirmed") == 1


@pytest.mark.parametrize("row", [
    {"type": "dialogue", "character": None, "text": "Content warning.", "main_menu_context": True},
    {"type": "narration", "text": "Startup line.", "startup": True},
    {"type": "narration", "text": "Adapter notice.", "source": "adapter"},
])
def test_title_side_startup_and_adapter_rows_never_confirm_gameplay(row):
    gs = GameState()
    gs.push_event({"type": "game_started"})
    gs.push_event(row)
    assert "gameplay_confirmed" not in _types(gs)
    assert gs.get_state()["gameplay_seen"] is False


def test_left_to_title_holds_the_final_snapshot_without_closing_the_stream():
    gs = GameState()
    _played(gs)
    gs.push_event({"type": "stats_update", "stats": {"gold": 950}})
    gs.push_event({"type": "game_state", "interactions": [], "choices": [], "stats": {"gold": 950}})
    gs.push_event({"type": "left_to_title"})
    # The title's first scrape: Ren'Py has reset the store by now.
    gs.push_event({"type": "game_state", "interactions": [], "choices": [], "stats": {"gold": 0}})
    state = gs.get_state()
    assert state["status"] != "ended"
    assert state["game_state"]["stats"] == {"gold": 950}
    assert "game_terminal" not in state
    assert state["game_state"].get("progress_frozen") is True
    # The engine's start callback on the automatic title restart is not new
    # gameplay; the held snapshot stays until gameplay is confirmed.
    gs.push_event({"type": "game_started"})
    assert gs._title_hold is True
    gs.push_event({"type": "dialogue", "character": "A", "text": "New run.", "main_menu_context": False})
    assert gs._title_hold is False


def test_an_adapter_ending_retires_nothing_and_an_epilogue_prompt_stays_answerable():
    gs = GameState()
    _played(gs)
    gs.set_pending_request({"type": "input_request", "id": "epilogue-name", "prompt": "Your name?",
                            "main_menu_context": False})
    gs.push_event({"type": "progress_change", "to": "ending_good", "game_terminal": True})
    gs.push_event({"type": "ending", "basis": "adapter", "node": "ending_good", "label": "Good ending"})
    assert gs.pending_request and gs.pending_request["id"] == "epilogue-name"
    assert gs.get_state()["status"] == "waiting_for_input"
    assert "ending" in _types(gs)


@pytest.mark.parametrize("policy, declared, published", [
    (None, False, True), (None, True, False), (True, True, True), (False, False, False),
])
def test_inferred_ending_policy(policy, declared, published):
    gs = GameState()
    gs.update_config({"infer_endings": policy})
    _played(gs)
    gs.push_event({"type": "ending", "basis": "inferred", "adapter_declared": declared})
    assert ("ending" in _types(gs)) is published


@pytest.mark.parametrize("etype, knowledge", [("process_exiting", "exiting"), ("process_gone", "gone")])
def test_process_facts_close_the_stream_and_say_what_is_known(etype, knowledge):
    gs = GameState()
    _played(gs)
    gs.push_event({"type": etype, "reason": "quit"})
    state = gs.get_state()
    assert state["status"] == "ended" and state["process"] == knowledge


# ---------------------------------------------------------------- format

def test_wait_renders_each_row_once_and_lists_what_this_result_delivered():
    events = [
        {"type": "dialogue", "character": "A", "text": "Farewell.", "_seq": 5},
        {"type": "ending", "basis": "inferred", "_seq": 6},
        {"type": "left_to_title", "_seq": 7},
        {"type": "game_resumed", "reason": "load", "_seq": 8},
        {"type": "narration", "text": "Morning again.", "_seq": 9},
    ]
    data = build_wait_data(events)
    assert [e["seq"] for e in data["endings"]] == [6]
    assert [e["type"] for e in data["lifecycle"]] == ["left_to_title", "game_resumed"]
    assert "stream_closed" not in data
    text = format_wait_text(data)["text"]
    assert text.count("[Ending reached (inferred") == 1
    assert text.count("[Returned to the title.]") == 1
    assert "GAME ENDED" not in text


def test_reservation_closure_says_the_exit_is_unconfirmed():
    data = build_wait_data([{"type": "reservation_ended", "process": "unconfirmed", "_seq": 3}],
                           stream_closed=True)
    assert data["stream_closed"] is True
    assert "game exit unconfirmed" in str(format_wait_text(data))


# ---------------------------------------------------------------- shim

def _classifier(story_observed, agent=False, declared=False):
    events = []
    runtime = NS(_vnf_gameplay_seen=True, _vnf_story_observed=story_observed,
                 _vnf_agent_title_return=agent, adapter_ending_events=declared)
    ns = load_shim_functions("_vnf_classify_title_return", namespace=dict(
        _vnf_runtime=runtime, _vnf_client=NS(push_event=events.append),
        _VNF_NATIVE_DICT_TYPE=dict, _vnf_time_module=__import__("time"), _vnf_log=lambda *a: None))
    ns["_vnf_classify_title_return"]()
    return [dict(e) for e in events], runtime


def test_shim_infers_an_ending_before_the_title_transition_after_observed_story():
    events, runtime = _classifier(3)
    assert [e["type"] for e in events] == ["ending", "left_to_title"]
    assert events[0]["basis"] == "inferred" and events[0]["adapter_declared"] is False
    assert (runtime._vnf_story_observed, runtime._vnf_gameplay_seen) == (0, False)


def test_shim_never_infers_an_ending_for_an_agent_caused_return_or_without_story():
    events, _ = _classifier(5, agent=True)
    assert [e["type"] for e in events] == ["left_to_title"] and events[0]["caused_by"] == "agent"
    events, _ = _classifier(0)
    assert [e["type"] for e in events] == ["left_to_title"]


def _gameplay_hook(event, main_menu=False):
    runtime = NS(_vnf_gameplay_seen=False, _vnf_story_observed=0, _vnf_last_context="in_game",
                 _vnf_auto_advance_active=True)
    ns = load_shim_functions("_vnf_note_gameplay_event", namespace=dict(
        renpy=NS(store=NS(main_menu=main_menu)), _vnf_runtime=runtime,
        _vnf_in_replay=lambda: False, _vnf_in_engine_startup=lambda: False,
        vnf_player=NS(auto_advance_on_start=False), _vnf_enable_auto_advance=lambda: None))
    ns["_vnf_note_gameplay_event"](event)
    return runtime


@pytest.mark.parametrize("event, counted", [
    ({"type": "dialogue", "text": "x"}, 1),
    ({"type": "narration", "text": "x", "source": "text_overlay"}, 1),
    ({"type": "choice_request", "choices": ["a"]}, 0),
    ({"type": "narration", "text": "x", "source": "adapter"}, 0),
    ({"type": "input_request", "prompt": "Name?"}, 0),
])
def test_heuristic_evidence_is_an_observed_say_line_not_a_shown_menu(event, counted):
    runtime = _gameplay_hook(event)
    assert runtime._vnf_story_observed == counted
    assert runtime._vnf_gameplay_seen is True


def test_title_side_story_is_not_heuristic_evidence():
    assert _gameplay_hook({"type": "dialogue", "text": "Warning."}, main_menu=True)._vnf_story_observed == 0


def _restart_env(depth=1, same_scope=True, main_menu_cls=None):
    scope = object()
    main_menu_cls = main_menu_cls or type("MainMenu", (), {})
    runtime = NS(agent_action_depth=depth, agent_action_scope=scope if same_scope else object(),
                 native_dismiss_scope=scope, _vnf_agent_title_return=False)
    calls = []
    ns = load_shim_functions("_vnf_diag_full_restart", "_vnf_main_menu_executing", namespace=dict(
        vnf_player=NS(enabled=True, debug=False), _vnf_runtime=runtime,
        renpy=NS(store=NS(MainMenu=main_menu_cls)), _vnf_bi_type=type,
        _vnf_sys_mod=__import__("sys"), _VNF_CONTROL_EXCEPTIONS=(),
        _vnf_engine_entry=lambda *a: None, _vnf_cancel_button_observation=None,
        _vnf_cancel_unexecuted_native_actions=None,
        _vnf_orig_full_restart=lambda *a, **k: calls.append("restart")))
    return ns, runtime, calls, main_menu_cls


@pytest.mark.parametrize("depth, same_scope, flagged", [(1, True, True), (0, True, False), (1, False, False)])
def test_a_restart_run_by_an_executing_main_menu_in_agent_scope_is_the_agent_leaving(depth, same_scope, flagged):
    ns, runtime, calls, _ = _restart_env(depth, same_scope)
    restart = ns["_vnf_diag_full_restart"]

    class MainMenu:
        def __call__(self):
            return restart()
    ns["renpy"].store.MainMenu = MainMenu
    MainMenu()()
    assert runtime._vnf_agent_title_return is flagged and calls == ["restart"]


def test_a_game_action_restarting_before_an_unreachable_main_menu_is_not_the_agent():
    ns, runtime, calls, _ = _restart_env()
    ns["_vnf_diag_full_restart"]()  # the game's own final action
    assert runtime._vnf_agent_title_return is False and calls == ["restart"]


def test_a_failed_native_restart_undoes_its_attribution():
    ns, runtime, _, _ = _restart_env()

    def failing(*a, **k):
        raise IOError("quit save failed")
    ns["_vnf_orig_full_restart"] = failing

    class MainMenu:
        def __call__(self):
            return ns["_vnf_diag_full_restart"]()
    ns["renpy"].store.MainMenu = MainMenu
    with pytest.raises(IOError):
        MainMenu()()
    assert runtime._vnf_agent_title_return is False


def _progress(graph, current=None, emitted=()):
    events = []
    ns = load_shim_functions(
        "_vnf_publish_adapter_ending", "_vnf_baseline_progress_checks", "_vnf_defer_progress_baseline",
        "_vnf_settle_unknown_progress_baseline",
        "_vnf_periodic_progress_check", "_vnf_check_progress_nodes", "_vnf_sample_ending_checks",
        "_vnf_progress_node_event", "_vnf_on_label",
        namespace=dict(
            _vnf_progress_graph=graph, _vnf_progress_emitted=set(emitted), _vnf_progress_unknown=set(), _vnf_ending_edges_open=set(), _vnf_progress_label_reach=set(),
            renpy=NS(store=NS(main_menu=False)), _vnf_in_engine_startup=lambda: False,
            _vnf_current_progress_node=current, _vnf_client=NS(push_event=events.append),
            _VNF_NATIVE_DICT_TYPE=dict, _vnf_time=__import__("time"), _vnf_in_replay=lambda: False,
            _VNF_CONTROL_EXCEPTIONS=(), _vnf_log=lambda *a: None,
            _vnf_note_adapter_failure=lambda *a: None, _vnf_bi_type=type,
            vnf_player=NS(enabled=True), _VNF_MAX_LABEL_HISTORY=50,
            _vnf_label_history=(), _vnf_visited_progress_nodes=()))
    return ns, events


def test_entering_a_terminal_label_node_publishes_one_adapter_ending():
    graph = {"good_end": {"game_terminal": True, "label": "Good ending"}, "act2": {}}
    ns, events = _progress(graph, current="act2")
    ns["_vnf_on_label"]("good_end")
    ns["_vnf_on_label"]("good_end")
    endings = [e for e in events if e.get("type") == "ending"]
    assert endings == [dict(endings[0], type="ending", basis="adapter", node="good_end", label="Good ending")]


def test_a_restored_terminal_check_node_is_a_baseline_not_a_new_ending():
    graph = {"credits": {"check": lambda: True, "game_terminal": True}}
    ns, events = _progress(graph)
    ns["_vnf_baseline_progress_checks"]()  # the load/rollback restore
    ns["_vnf_periodic_progress_check"]()
    assert not [e for e in events if e.get("type") == "ending"]
    # Reaching it afresh (false, then true again) is a new edge.
    graph["credits"]["check"] = lambda: False
    ns["_vnf_periodic_progress_check"]()
    graph["credits"]["check"] = lambda: True
    ns["_vnf_periodic_progress_check"]()
    assert [e["type"] for e in events if e.get("type") == "ending"] == ["ending"]


# ---------------------------------------------------------------- Ending events v3.1

def test_lifecycle_facts_and_endings_use_retained_delivery():
    import pathlib
    source = (pathlib.Path(__file__).resolve().parents[1] / "vnflight.rpy").read_text(encoding="utf-8")
    flat = " ".join(source.split())
    # Endings travel in the lifecycle lane too: never rewritten into a story gap.
    assert ('LIFECYCLE_OCCURRENCES = ("game_started", "left_to_title", "process_exiting", "mod_loaded", '
            '"ending")') in flat


def test_a_node_with_a_label_trigger_and_a_check_publishes_one_ending():
    graph = {"good_end": {"game_terminal": True, "check": lambda: True}, "act2": {}}
    ns, events = _progress(graph, current="act2")
    ns["_vnf_on_label"]("good_end")
    ns["_vnf_periodic_progress_check"]()
    assert [e["type"] for e in events].count("ending") == 1
    ns2, events2 = _progress(dict(graph), current="act2")
    ns2["_vnf_periodic_progress_check"]()
    ns2["_vnf_on_label"]("good_end")
    assert [e["type"] for e in events2].count("ending") == 1


def test_the_reservation_closure_row_survives_archive_recovery(tmp_path):
    from vnflight.bridge import SlotManager
    manager = SlotManager(storage_dir=str(tmp_path))
    slot = manager.assign("owned-ending-test")
    state = manager.get(slot)
    state.push_event({"type": "narration", "text": "Story.", "main_menu_context": False})
    state.set_pending_request({"type": "choice_request", "id": "menu", "choices": ["Left", "Right"]})
    assert state.submit_command_with_ack(dict(name="act", args={"index": 1}, nonce="n1",
                                              reset_generation=0))[0]
    assert manager.free_with_status(slot)[0]
    live = [e["type"] for e in manager.get_transaction_archive(slot).get_transcript()]
    assert live[-1] == "reservation_ended"
    restored = SlotManager(storage_dir=str(tmp_path)).get_transaction_archive(slot)
    rows = restored.get_transcript()
    assert [e["type"] for e in rows] == ["reservation_ended"]
    assert rows[0]["process"] == "unconfirmed"


# ---------------------------------------------------------------- Retained delivery and tail reads

def test_tail_reads_never_erase_delivered_endings_or_lifecycle():
    from vnflight.handlers import _merged_occurrences
    first = {"endings": [{"type": "ending", "basis": "adapter", "seq": 10}],
             "lifecycle": [{"type": "left_to_title", "seq": 11}]}
    later = {"lifecycle": [{"type": "left_to_title", "seq": 11}, {"type": "game_resumed", "seq": 12}]}
    merged = _merged_occurrences(first, later)
    assert [row["seq"] for row in merged["endings"]] == [10]
    assert [row["seq"] for row in merged["lifecycle"]] == [11, 12]


def test_a_replay_never_produces_an_ending():
    gs = GameState()
    _played(gs)
    gs.push_event({"type": "ending", "basis": "adapter", "node": "good", "replay": True})
    assert "ending" not in _types(gs)
    data = build_wait_data([{"type": "ending", "basis": "adapter", "replay": True, "_seq": 4}])
    assert "endings" not in data
    graph = {"good": {"game_terminal": True, "check": lambda: True}, "act": {}}
    ns, events = _progress(graph, current="act")
    ns["_vnf_in_replay"] = lambda: True
    ns["_vnf_on_label"]("good")
    assert events == [] and ns["_vnf_progress_emitted"] == set()


def test_the_adapter_declaration_is_reset_on_every_init_cycle():
    import pathlib
    source = (pathlib.Path(__file__).resolve().parents[1] / "vnflight.rpy").read_text(encoding="utf-8")
    reset = source.index("    _vnf_runtime.adapter_ending_events = False\n")
    rebinding = source.index('_vnf_runtime = _vnf_sys.modules.setdefault(')
    assert 0 < reset - rebinding < 2000


def test_recovered_archive_keeps_the_process_knowledge_it_recorded(tmp_path):
    from vnflight.bridge import SlotManager
    manager = SlotManager(storage_dir=str(tmp_path))
    slot = manager.assign("owned-ending-test")
    state = manager.get(slot)
    state.push_event({"type": "narration", "text": "Story.", "main_menu_context": False})
    state.set_pending_request({"type": "choice_request", "id": "menu", "choices": ["Left"]})
    assert state.submit_command_with_ack(dict(name="act", args={"index": 1}, nonce="n2",
                                              reset_generation=0))[0]
    state.push_event({"type": "process_gone", "reason": "process_exit_unreported"})
    manager.free_with_status(slot)
    live = manager.get_transaction_archive(slot).get_transcript()
    restored = SlotManager(storage_dir=str(tmp_path)).get_transaction_archive(slot)
    closure = restored.get_transcript()[-1]
    assert closure == live[-1] and closure["process"] == "gone"
    assert restored.get_state()["process"] == "gone"


# ---------------------------------------------------------------- Check baselines across restores

def test_a_check_failing_during_restore_establishes_its_baseline_later():
    state = {"ready": False}

    def check():
        if not state["ready"]:
            raise AttributeError("not ready")
        return True
    graph = {"credits": {"check": check, "game_terminal": True, "label_trigger": False}}
    ns, events = _progress(graph)
    ns["_vnf_baseline_progress_checks"]()   # the load restore; the check raises
    state["ready"] = True
    ns["_vnf_periodic_progress_check"]()   # first success: the restored baseline
    assert not [e for e in events if e.get("type") == "ending"]


def test_a_check_still_true_across_the_title_restart_is_not_a_new_ending():
    graph = {"credits": {"check": lambda: True, "game_terminal": True, "label_trigger": False}}
    ns, events = _progress(graph)
    ns["_vnf_periodic_progress_check"]()
    assert [e["type"] for e in events].count("ending") == 1
    ns["_vnf_defer_progress_baseline"]()    # the engine start callback
    ns["renpy"].store.main_menu = True
    ns["_vnf_periodic_progress_check"]()    # at the title: no new edges
    ns["renpy"].store.main_menu = False
    ns["_vnf_periodic_progress_check"]()    # first gameplay observation: baseline
    assert [e["type"] for e in events].count("ending") == 1
    graph["credits"]["check"] = lambda: False
    ns["_vnf_periodic_progress_check"]()
    graph["credits"]["check"] = lambda: True
    ns["_vnf_periodic_progress_check"]()    # reached again in gameplay
    assert [e["type"] for e in events].count("ending") == 2


def test_a_closed_stream_overrides_cached_controls():
    from vnflight.format import build_state_data, format_state_text
    gs = GameState()
    _played(gs)
    gs.push_event({"type": "game_state", "interactions": [{"label": "North", "type": "button"}],
                   "screen_buttons": [{"label": "North"}]})
    gs.push_event({"type": "process_gone", "reason": "process_exit_unreported"})
    data = build_state_data(gs.get_state())
    assert data["stream_closed"] is True and data["controls"] == [] and data["process"] == "gone"
    assert "North" not in str(format_state_text(data))


def test_an_informational_ending_keeps_the_story_handback():
    from vnflight.handlers import _WaitStoryHandback
    assert "ending" not in _WaitStoryHandback._DECISION_EVENT_TYPES
    assert "left_to_title" in _WaitStoryHandback._DECISION_EVENT_TYPES


@pytest.mark.parametrize("lifecycle, fresh", [
    ([], True),
    ([{"type": "left_to_title", "seq": 7}], True),
    ([{"type": "game_resumed", "reason": "load", "seq": 8}], False),
    ([{"type": "gameplay_confirmed", "seq": 9}], False),
])
def test_the_cli_stops_only_on_a_fresh_ending(lifecycle, fresh):
    from vnflight.cli import _has_fresh_ending
    result = {"endings": [{"type": "ending", "basis": "inferred", "seq": 6}], "lifecycle": lifecycle}
    assert _has_fresh_ending(result) is fresh


# ---------------------------------------------------------------- Every reach of a terminal node

def test_every_reach_of_a_label_and_check_terminal_node_publishes_its_ending():
    graph = {"good_end": {"game_terminal": True, "check": lambda: True}, "chapter": {}}
    ns, events = _progress(graph, current="chapter")
    for _ in range(2):
        ns["_vnf_on_label"]("good_end")
        ns["_vnf_periodic_progress_check"]()
        ns["_vnf_on_label"]("chapter")
    assert [e["type"] for e in events].count("ending") == 2
    # Rearmed by the check while still at the node: a new edge too.
    ns2, events2 = _progress(dict(graph), current="chapter")
    ns2["_vnf_on_label"]("good_end")
    ns2["_vnf_periodic_progress_check"]()
    graph2 = ns2["_vnf_progress_graph"]
    graph2["good_end"] = dict(graph2["good_end"], check=lambda: False)
    ns2["_vnf_periodic_progress_check"]()
    graph2["good_end"] = dict(graph2["good_end"], check=lambda: True)
    ns2["_vnf_periodic_progress_check"]()
    assert [e["type"] for e in events2].count("ending") == 2  # the check rearmed: a new edge


def test_any_wait_result_carrying_a_closing_row_is_closed():
    from vnflight.client import WaitResult
    assert WaitResult(events=[{"type": "process_gone", "_seq": 4}]).stream_closed is True
    assert WaitResult(events=[{"type": "left_to_title", "_seq": 4}]).stream_closed is False


# ---------------------------------------------------------------- Held final progress

def test_a_bare_startup_context_keeps_the_held_final_progress():
    gs = GameState()
    gs.push_event({"type": "game_started"})
    gs.push_event({"type": "context", "context": "in_game"})
    gs.push_event({"type": "narration", "text": "Play.", "main_menu_context": False})
    gs.push_event({"type": "game_state", "interactions": [], "choices": [], "stats": {"score": 9}})
    gs.push_event({"type": "game_started"})                      # the title restart
    gs.push_event({"type": "context", "context": "in_game"})      # a startup interaction
    gs.push_event({"type": "left_to_title"})
    gs.push_event({"type": "game_state", "interactions": [], "choices": [], "stats": {"score": 0}})
    served = gs.get_state()["game_state"]
    assert served["stats"] == {"score": 9} and served["progress_frozen"] is True


def test_the_first_gameplay_line_settles_unknown_baselines_so_a_later_ending_counts():
    state = {"reached": False}
    graph = {"credits": {"check": lambda: state["reached"], "game_terminal": True, "label_trigger": False}}
    ns, events = _progress(graph)
    ns["_vnf_defer_progress_baseline"]()          # engine start callback
    ns["_vnf_settle_unknown_progress_baseline"]()  # first gameplay line: False baseline
    state["reached"] = True                        # reached before the first periodic sample
    ns["_vnf_periodic_progress_check"]()
    assert [e["type"] for e in events].count("ending") == 1


def test_screen_action_settlement_keeps_endings_and_lifecycle_rows():
    from types import SimpleNamespace
    from vnflight.client import BridgeClient

    client = BridgeClient("http://127.0.0.1:9")
    kinds = [
        "ending",
        "left_to_title",
        "process_exiting",
        "process_gone",
        "reservation_ended",
        "dialogue",
        "narration",
        "screen_content",
    ]
    rows = [{"type": kind, "action_id": 9, "_seq": idx} for idx, kind in enumerate(kinds, 1)]
    client._prefetched_events = list(rows)
    client._wait_action_transaction = lambda *_a, **_kw: SimpleNamespace(
        events=list(rows),
        transaction={},
    )
    result = client.discard_rendered_action_transaction("n", action_id=9)
    for source in (result.events, client._prefetched_events):
        assert [row["type"] for row in source] == kinds[:-1]
    assert client._action_event_was_delivered((9, 8))


# ---------------------------------------------------------------- Loads and pending starts

def test_a_load_resolves_a_pending_start_so_an_epilogue_never_supersedes_a_new_ending():
    gs = GameState()
    _played(gs)
    gs.push_event({"type": "left_to_title"})
    gs.push_event({"type": "game_started"})                       # title restart
    gs.push_event({"type": "game_resumed", "reason": "load"})
    gs.push_event({"type": "ending", "basis": "adapter", "node": "good_end"})
    gs.push_event({"type": "dialogue", "character": "A", "text": "Epilogue.", "main_menu_context": False})
    kinds = [row["type"] for row in gs.get_state()["transcript"]]
    assert "gameplay_confirmed" not in kinds[kinds.index("game_resumed"):]


@pytest.mark.parametrize("entry, error", [
    ({"provides_ending_events": True, "requires_shim_api": 1}, None),
    ({"provides_ending_events": "yes", "requires_shim_api": 1}, "boolean"),
    ({"provides_ending_events": True, "requires_shim_api": 0}, ">= 1"),
])
def test_the_manifest_declaration_is_validated(entry, error):
    from vnflight.mod_fetch import validate_shim_api
    if error is None:
        validate_shim_api(dict(entry, file="owned.rpy"))
    else:
        with pytest.raises(ValueError, match=error):
            validate_shim_api(dict(entry, file="owned.rpy"))



# ---------------------------------------------------------------- Flags already set at a save

def test_a_flag_already_true_at_a_save_before_the_ending_does_not_swallow_its_reach():
    # Label+check node; the check reads a route flag already True at the save,
    # which was made before the ending label. Reaching the label after the
    # load is a new edge (spec 3.5), not a restored one.
    graph = {"good_end": {"game_terminal": True, "check": lambda: True}, "chapter": {}}
    ns, events = _progress(graph, current="chapter")
    ns["_vnf_baseline_progress_checks"]()             # the load restore
    ns["_vnf_settle_unknown_progress_baseline"]()     # first gameplay line
    ns["_vnf_on_label"]("good_end")
    assert [e["type"] for e in events].count("ending") == 1


def _scripted_client(current):
    from vnflight.client import BridgeClient

    def get(path, params=None, timeout=3):
        gs = current[0]
        if path in ("/state", "/status"):
            return 200, gs.get_state(int((params or {}).get("since", 0)))
        if path == "/transaction":
            return 200, {"transaction": gs.get_action_transaction(params["action_nonce"])}
        if path == "/game_state":
            return 200, {"game_state": gs.get_state().get("game_state")}
        if path == "/pending":
            return 200, {"pending": gs.get_state().get("pending_request")}
        if path == "/screen":
            return 200, {"screen": gs.get_state().get("screen")}
        if path == "/transcript":
            return 200, {"transcript": gs.get_transcript()}
        raise AssertionError(path)

    client = BridgeClient()
    client._get = get
    return client


def test_truncated_ended_state_checks_for_remaining_story_until_drained():
    from vnflight.handlers import HandlerContext, handle_tool, render_tool_result_text

    gs = GameState()
    client = _scripted_client([gs])
    ctx = HandlerContext(client)
    gs.push_event({"type": "game_started"})
    gs.push_event({"type": "narration", "text": "Earlier.", "main_menu_context": False})
    handle_tool(ctx, "wait", {"timeout": 0.1})
    gs._MAX_STATE_TRANSCRIPT_BYTES = 512
    gs.push_event({"type": "narration", "text": "Final line.", "main_menu_context": False})
    gs.push_event({"type": "stats_update", "stats": {"entry": "x" * 800}})
    gs.push_event({"type": "process_exiting", "reason": "quit"})
    assert gs.get_state()["transcript_floor"] > client.cursor + 1

    def state():
        return render_tool_result_text(handle_tool(ctx, "state", {"format": "text"}))

    before = state()
    assert "check for any remaining output" in before and "Launch" not in before
    reply = handle_tool(ctx, "wait", {"format": "text", "timeout": 1})
    assert "Final line." in render_tool_result_text(reply)
    assert "session is over" in state()


def test_closure_knowledge_ends_with_the_binding_that_read_it():
    """FR-30: game A's closure must not close game B's results after rebinding."""
    from vnflight.handlers import HandlerContext, handle_tool

    old = GameState()
    old.push_event({"type": "process_gone", "reason": "process_exit"})
    new = GameState()
    new.push_event({"type": "game_started"})
    new.push_event({"type": "narration", "text": "New game starts.", "main_menu_context": False})
    new.set_pending_request({"type": "choice_request", "id": "c1", "choices": ["Continue"]})
    assert new.submit_command_with_ack({"name": "act", "nonce": "new-act", "args": {"index": 1},
                                        "reset_generation": 0})[0]
    assert new.consume_command()["nonce"] == "new-act"
    new.push_event({"type": "command_result", "command": "act", "nonce": "new-act", "success": True,
                    "resolved_as": "choice", "interaction_type": "choice"})
    new.push_event({"type": "narration", "text": "New action succeeded.", "main_menu_context": False})
    new.set_pending_request({"type": "choice_request", "id": "c2", "choices": ["Next chapter"]})

    current = [old]
    client = _scripted_client(current)
    ctx = HandlerContext(client)
    closed = handle_tool(ctx, "wait", {"timeout": 0, "format": "text"})
    assert closed.get("stream_closed") and closed.get("process") == "gone"
    # Within the same binding, closure stays a persistent fact.
    again = handle_tool(ctx, "wait", {"timeout": 0, "format": "text"})
    assert again.get("stream_closed")

    client.reset_binding()
    current[0] = new
    handle_tool(ctx, "state", {"format": "text"})
    client.mark_current_events_seen()
    after = handle_tool(ctx, "wait", {"action_nonce": "new-act", "timeout": 0, "format": "text"})
    assert not after.get("stream_closed")
    assert after.get("process") is None
    assert "Next chapter" in str(after.get("controls"))


def test_binding_a_new_credential_forgets_the_old_closure():
    client = _scripted_client([GameState()])
    client._stream_closed_seen, client._stream_process = True, "gone"
    client.bind_credential(None)
    assert client._stream_closed_seen is False and client._stream_process is None


@pytest.mark.parametrize("timeout", [0, 0.4])
def test_wait_drains_parked_save_story_and_archived_ending_together(tmp_path, monkeypatch, timeout):
    from inmem_bridge_helpers import _inmem_bridge_client
    from vnflight.handlers import HandlerContext, handle_tool

    manager, client, shim, *_ = _inmem_bridge_client(tmp_path)
    slot = client.credential.binding.slot_id
    game = manager.get(slot)
    ctx = HandlerContext(client, output_format="json")
    post = client._post

    def complete_save(path, data, **kwargs):
        response = post(path, data, **kwargs)
        if path == "/command" and response[0] == 200:
            command = game.consume_command()
            assert command["name"] == "save"
            assert shim("POST", "event", dict(type="command_result", command="save",
                                              nonce=command["nonce"], success=True))[0] == 200
        return response

    try:
        monkeypatch.setattr(client, "_post", complete_save)
        assert shim("POST", "event", dict(type="narration", text="Earlier."))[0] == 200
        assert handle_tool(ctx, "save", {})["success"]
        assert [row["text"] for row in client._prefetched_events] == ["Earlier."]
        assert shim("POST", "event", dict(type="narration", text="Final line."))[0] == 200
        assert shim("POST", "event", dict(type="ending", basis="inferred"))[0] == 200
        assert manager.free_with_status(slot)[0]
        assert handle_tool(ctx, "state", {})["reservation_ended"]
        result = handle_tool(ctx, "wait", {"timeout": timeout})
        assert result["stream_closed"]
        assert [row["text"] for row in result["story"][:2]] == ["Earlier.", "Final line."]
        assert [row["seq"] for row in result["endings"]] == [4]
        assert [row["seq"] for row in result["lifecycle"]] == [client.cursor] == [5]
        again = handle_tool(ctx, "wait", {"timeout": 0})
        assert again["stream_closed"] and not again.get("story") and not again.get("endings")
    finally:
        game._durability.close()


@pytest.mark.parametrize("timeout", [0, 0.4])
@pytest.mark.parametrize("archived", [True, False])
def test_settled_act_leaves_a_foreign_ending_for_the_next_wait(tmp_path, monkeypatch, timeout, archived):
    from inmem_bridge_helpers import _inmem_bridge_client
    from vnflight.handlers import HandlerContext, handle_tool

    manager, client, shim, *_ = _inmem_bridge_client(tmp_path)
    slot = client.credential.binding.slot_id
    game = manager.get(slot)
    other = type(client)(client.bridge_url, credential=client.credential)
    first, second = [HandlerContext(c, output_format="json") for c in (client, other)]

    def play(ctx, request, nonce, text):
        assert handle_tool(ctx, "wait", {"timeout": 0.4})["pending"]["id"] == request
        receipt = handle_tool(ctx, "act", dict(target="1", wait=False, action_nonce=nonce))
        assert receipt["transaction_state"] == "accepted"
        assert game.consume_command()["nonce"] == nonce
        assert shim("POST", "event", dict(type="command_result", command="act", nonce=nonce,
                                          success=True, execution_applied=True, resolved_as="choice"))[0] == 200
        assert shim("POST", "event", dict(type="narration", text=text))[0] == 200

    try:
        monkeypatch.setattr(game, "_ACTION_SETTLE_GRACE", 0)
        assert shim("POST", "request", dict(type="choice_request", id="q1", choices=["Open", "Leave"]))[0] == 200
        play(first, "q1", "act1", "The door opens.")
        assert shim("POST", "request", dict(type="choice_request", id="q2", choices=["Enter", "Back"]))[0] == 200
        play(second, "q2", "act2", "You step inside.")
        assert shim("POST", "event", dict(type="ending", basis="inferred"))[0] == 200
        if archived:
            assert manager.free_with_status(slot)[0]
        else:
            game.push_event({"type": "process_gone", "reason": "process_exit"})

        prefix = handle_tool(first, "wait", {"timeout": timeout})
        assert not prefix.get("stream_closed") and not prefix.get("pending")
        assert "wait" in prefix["closure_note"] and not prefix.get("warning")
        assert [row["text"] for row in prefix["story"]] == ["The door opens."]
        assert not prefix.get("endings") and not prefix.get("lifecycle")
        # A timeout validating the held suffix or a disconnected bridge
        # cannot convert an observed process exit into completed delivery.
        held = list(client._prefetched_events)
        assert held
        with monkeypatch.context() as interrupted:
            interrupted.setattr(client, "_get", lambda *a, **kw: (0, None))
            missed = handle_tool(first, "wait", {"timeout": 0})
            assert not missed.get("stream_closed") and missed["reason"] == "state_read_failed"
            interrupted.setattr(client, "_bridge_up", False)
            interrupted.setattr(client, "_request", lambda *a, **kw: (0, None))
            offline = handle_tool(first, "wait", {"timeout": 0})
            assert not offline.get("stream_closed") and offline["reason"] == "bridge_unavailable"
            assert client._prefetched_events == held
        tail = handle_tool(first, "wait", {"timeout": 0})
        assert tail["stream_closed"] and tail["story"][0]["text"] == "You step inside."
        assert [row["seq"] for row in tail["endings"]] == [7]
        assert [row["seq"] for row in tail["lifecycle"]] == [8]
        again = handle_tool(first, "wait", {"timeout": 0})
        assert again["stream_closed"] and not again.get("story") and not again.get("endings")
    finally:
        game._durability.close()


def test_archived_tail_stops_before_a_foreign_action_even_after_prefetch():
    from vnflight.client import BridgeClient

    client = BridgeClient()
    client.instance_id = "same"
    client.cursor = 1
    client.reservation_ended = True
    client._hold_events([dict(type="narration", text="Earlier.", _seq=1)])
    tail = [dict(type="narration", action_id=2, text="Different action.", _seq=2),
            dict(type="reservation_ended", process="unconfirmed", _seq=3)]

    def archived(path, params, **kwargs):
        assert path == "/state"
        return 200, dict(status="ended", reservation_ended=True, instance_id="same", transcript_seq=3,
                         transcript=[row for row in tail if row["_seq"] > int(params["since"])])

    client._get = archived
    first = client.wait(timeout=0, ordinary_only=True, ordinary_action_id=1)
    assert first.foreign_action_boundary and not first.stream_closed
    assert [row["_seq"] for row in first.events] == [1]
    second = client.wait(timeout=0)
    assert second.stream_closed and [row["_seq"] for row in second.events] == [2, 3]


def test_the_closing_drain_waits_for_transcript_rows_not_screenshots():
    """A screenshot counted after the closing row is not an unread story row."""
    from vnflight.handlers import HandlerContext, handle_tool

    gs = GameState()
    gs.push_event({"type": "game_started"})
    gs.push_event({"type": "narration", "text": "Goodbye.", "main_menu_context": False})
    client = _scripted_client([gs])
    handle_tool(HandlerContext(client), "wait", {"timeout": 0, "format": "text"})
    gs.push_event({"type": "process_exiting", "reason": "quit"})
    gs.push_event({"type": "screenshot", "image": "iVBORw0KGgo=", "capture_id": "c1"})
    state = gs.get_state()
    assert state["transcript_seq"] < state["event_counter"]
    for _ in range(2):
        result = client.wait(timeout=0.3)
        assert result.stream_closed
        assert (result.transaction or {}).get("reason") != "final_rows_unread"


def test_a_closed_wait_keeps_no_timer_or_input_surface():
    from vnflight.handlers import HandlerContext, handle_tool

    gs = GameState()
    gs.push_event({"type": "game_started"})
    gs.push_event({"type": "context", "context": "in_game"})
    gs.push_event({"type": "dialogue", "character": "A", "text": "Quick!", "main_menu_context": False})
    gs.set_pending_request({"type": "choice_request", "id": "c1", "choices": ["Jump", "Duck"]})
    gs.push_event({"type": "game_state", "choices": ["Jump", "Duck"],
                   "timed_choice": {"remaining": 5, "held": True, "mode": "hold"},
                   "input_controls": [{"kind": "bar", "label": "Volume", "id": "input:vol",
                                       "screen": "hud", "layer": "screens", "value": 3, "range": 10,
                                       "step": 1, "availability": "operable", "screen_sensitive": True,
                                       "units": "adjustment_position", "integer_range": True,
                                       "operations": ["adjust"]}]})
    ctx = HandlerContext(_scripted_client([gs]))
    live = handle_tool(ctx, "wait", {"timeout": 0.3, "format": "text"})
    assert live.get("timed_choice") and live.get("input_controls")
    gs.push_event({"type": "process_exiting", "reason": "quit"})
    for _ in range(2):
        closed = handle_tool(ctx, "wait", {"timeout": 0.3, "format": "text"})
        assert closed.get("stream_closed")
        for key in ("timed_choice", "input_controls", "pacing_guidance", "input_guidance"):
            assert not closed.get(key), key


def test_the_closure_note_does_not_claim_a_quit_it_does_not_know():
    from vnflight.handlers import HandlerContext, _closure_note

    client = _scripted_client([GameState()])
    ctx = HandlerContext(client)
    assert _closure_note(ctx).startswith("This session's stream is closing")
    client._stream_process = "exiting"
    assert _closure_note(ctx).startswith("The game is closing")


def test_progress_edges_are_owned_by_the_baseline_helpers_not_the_timeline_reset():
    """A rollback inside a gallery replay must not erase the live baseline."""
    ns = load_shim_functions("_vnf_state_lifetimes")
    collections = ns["_vnf_state_lifetimes"]()["collections"]
    for name in ("_vnf_progress_emitted", "_vnf_progress_unknown",
                 "_vnf_ending_edges_open", "_vnf_progress_label_reach"):
        assert collections[name] == "progress-owner", name
    graph = {"credits": {"check": lambda: True, "game_terminal": True, "label_trigger": False}}
    ns, _events = _progress(graph)
    ns["_vnf_progress_label_reach"].add("credits")
    ns["_vnf_defer_progress_baseline"]()
    assert not ns["_vnf_progress_label_reach"]


def test_a_recovered_archive_reports_the_rows_it_no_longer_holds(tmp_path):
    from vnflight.bridge import SlotManager
    from vnflight.client import transcript_gap
    manager = SlotManager(storage_dir=str(tmp_path))
    slot = manager.assign("owned-ending-gap")
    state = manager.get(slot)
    state.push_event({"type": "narration", "text": "Story.", "main_menu_context": False})
    state.set_pending_request({"type": "choice_request", "id": "menu", "choices": ["Left"]})
    assert state.submit_command_with_ack(dict(name="act", args={"index": 1}, nonce="n3",
                                              reset_generation=0))[0]
    state.push_event({"type": "narration", "text": "Unread.", "main_menu_context": False})
    state.push_event({"type": "process_exiting", "reason": "quit"})
    manager.free_with_status(slot)
    restored = SlotManager(storage_dir=str(tmp_path)).get_transaction_archive(slot)
    data = restored.get_state()
    closure_seq = data["transcript"][-1]["_seq"]
    assert data["transcript_floor"] == closure_seq
    assert data["transcript_floor_reason"] == "archive_recovery"
    assert transcript_gap(None, data["transcript_floor"], data["transcript_floor_reason"]) == (1, closure_seq - 1)


def test_an_act_refusal_after_the_reservation_ended_keeps_the_known_process():
    from vnflight.handlers import HandlerContext, handle_tool

    client = _scripted_client([GameState()])
    client.reservation_ended, client._stream_process = True, "exiting"
    result = handle_tool(HandlerContext(client), "act", {"target": "1", "format": "json"})
    assert result.get("reason") == "reservation_ended"
    assert result.get("process") == "exiting"


def test_a_stream_ending_while_wait_composes_is_reported_as_closing():
    """The decision did not resolve: the game exited under the composition read."""
    from vnflight.handlers import HandlerContext, _replace_stale_pending_from_state

    gs = GameState()
    gs.push_event({"type": "game_started"})
    gs.push_event({"type": "process_exiting", "reason": "quit"})
    client = _scripted_client([gs])
    data = {"pending": {"type": "choice_request", "id": "c1", "choices": ["Go"]}}
    _replace_stale_pending_from_state(HandlerContext(client), data)
    assert data.get("_closure_pending")
    assert client._stream_process == "exiting"


@pytest.mark.parametrize("main_menu, replay, counted", [
    (False, False, 1), (True, False, 0), (False, True, 0),
])
def test_a_picked_choice_is_story_progress_in_gameplay_only(main_menu, replay, counted):
    """A choice counts when made; a menu a load redisplays does not."""
    runtime = NS(_vnf_story_observed=0)
    ns = load_shim_functions("_vnf_note_story_choice", namespace=dict(
        renpy=NS(store=NS(main_menu=main_menu, _in_replay="replay" if replay else None)),
        _vnf_runtime=runtime, _vnf_in_engine_startup=lambda: False))
    ns["_vnf_note_story_choice"]()
    assert runtime._vnf_story_observed == counted


def test_menu_completion_counts_every_pick_but_not_a_menu_ended_by_other_code():
    from pathlib import Path
    shim = (Path(__file__).resolve().parents[1] / "vnflight.rpy").read_text(encoding="utf-8")
    body = shim[shim.index("def _complete_menu(rv, published):"):]
    body = body[:body.index("_strict_autoskip_request = False")]
    assert 'note_choice = globals().get("_vnf_note_story_choice")' in body
    assert 'if matched_labels and callable(note_choice):' in body


def test_an_unnamed_surface_is_closing_too_when_the_stream_ended():
    """Buttons without a request id follow the same closing rule."""
    from vnflight.handlers import HandlerContext, _replace_stale_pending_from_state

    gs = GameState()
    gs.push_event({"type": "game_started"})
    gs.push_event({"type": "process_exiting", "reason": "quit"})
    client = _scripted_client([gs])
    data = {"buttons": "--- OTHER ---\n  1: North", "_interactions": [{"label": "North"}]}
    _replace_stale_pending_from_state(HandlerContext(client), data)
    assert data.get("_closure_pending")
    assert client._stream_process == "exiting"


def test_a_fresh_clients_act_refusal_uses_its_own_preflight_process():
    """The preflight state read knows the process; the refusal says so."""
    from vnflight.handlers import HandlerContext, handle_tool

    gs = GameState()
    gs.push_event({"type": "game_started"})
    gs.push_event({"type": "process_exiting", "reason": "quit"})
    gs._seal_and_flush_transactions(terminalize=True)
    client = _scripted_client([gs])
    original = client._get

    def get(path, params=None, timeout=3):
        code, body = original(path, params, timeout)
        if path in ("/state", "/status") and isinstance(body, dict):
            body = dict(body, reservation_ended=True)
        return code, body
    client._get = get
    result = handle_tool(HandlerContext(client), "act", {"target": "1", "format": "json"})
    assert result.get("reason") == "reservation_ended"
    assert result.get("process") == "exiting"


def test_a_caught_up_client_sees_no_false_gap_after_archive_recovery(tmp_path):
    """The recovered archive has a new instance id but the same sequence."""
    from vnflight.bridge import SlotManager
    from vnflight.client import BridgeClient
    from vnflight.handlers import HandlerContext, handle_tool

    manager = SlotManager(storage_dir=str(tmp_path))
    slot = manager.assign("owned-ending-caught-up")
    live = manager.get(slot)
    live.push_event({"type": "game_started"})
    live.push_event({"type": "narration", "text": "Story.", "main_menu_context": False})
    live.set_pending_request({"type": "choice_request", "id": "menu", "choices": ["Left"]})
    assert live.submit_command_with_ack(dict(name="act", args={"index": 1}, nonce="n4",
                                             reset_generation=0))[0]
    live.push_event({"type": "narration", "text": "The final line.", "main_menu_context": False})
    live.push_event({"type": "process_exiting", "reason": "quit"})
    current = [live, False]

    def get(path, params=None, timeout=3):
        gs, archived = current
        if path in ("/state", "/status"):
            st = gs.get_state(int((params or {}).get("since", 0)))
            if path == "/status":
                st["status"], st["transcript_seq"] = gs.closure_barrier(archived)
            if archived:
                st.update(status="ended", reservation_ended=True, screen=None, pending_request=None)
            return 200, st
        if path == "/transaction":
            return 200, {"transaction": gs.get_action_transaction(params["action_nonce"])}
        if path == "/game_state":
            return 200, {"game_state": {} if archived else gs.get_state().get("game_state"),
                         "reservation_ended": archived}
        if path in ("/pending", "/screen"):
            return 200, {path.strip("/"): None}
        if path == "/transcript":
            return 200, {"transcript": gs.get_transcript()}
        raise AssertionError(path)

    client = BridgeClient()
    client._get = get
    ctx = HandlerContext(client)
    assert handle_tool(ctx, "wait", {"timeout": 0.5, "format": "text"}).get("stream_closed")
    assert manager.free_with_status(slot)[0]
    current[:] = [SlotManager(storage_dir=str(tmp_path)).get_transaction_archive(slot), True]
    second = handle_tool(ctx, "wait", {"timeout": 0.5, "format": "text"})
    assert second.get("stream_closed")
    assert "transcript gap" not in (second.get("text") or "")


def test_the_last_composition_read_also_marks_a_closing_stream():
    """A timer- or input-only surface reaches only _merge_current_decision."""
    from vnflight.handlers import HandlerContext, _merge_current_decision

    gs = GameState()
    gs.push_event({"type": "game_started"})
    gs.push_event({"type": "process_exiting", "reason": "quit"})
    client = _scripted_client([gs])
    data = {"story": [{"type": "narration", "text": "Final words."}],
            "timed_choice": {"remaining": 5, "held": False, "mode": "real_time"}}
    _merge_current_decision(HandlerContext(client), data)
    assert data.get("_closure_pending")


@pytest.mark.parametrize("kind", ["input", "timer"])
def test_a_quiet_input_or_timer_surface_reports_a_closing_stream(kind):
    """FR-32: the game exits between the client wait and composition."""
    from vnflight.handlers import HandlerContext, handle_tool, render_tool_result_text

    gs = GameState()
    gs.push_event({"type": "game_started"})
    gs.push_event({"type": "context", "context": "in_game"})
    if kind == "input":
        gs.set_pending_request({"type": "input_request", "id": "name", "prompt": "Your name?"})
    else:
        gs.push_event({"type": "game_state", "interactions": [],
                       "timed_choice": {"remaining": 5, "held": False, "mode": "real_time"}})
    client = _scripted_client([gs])
    real_wait = client.wait

    def wait(**kwargs):
        result = real_wait(**kwargs)
        gs.push_event({"type": "process_exiting", "reason": "quit"})
        return result
    client.wait = wait
    result = handle_tool(HandlerContext(client), "wait", {"timeout": 0, "format": "text"})
    assert result.get("closure_note")
    assert not result.get("timed_choice") and not result.get("pacing_guidance")
    assert "No new dialogue" not in render_tool_result_text(result)


# ---------------------------------------------------------------- Sampling check-based ending nodes

def test_a_story_line_samples_check_based_ending_nodes_only():
    """A final card can pass to the title between 5 s samples; its own lines
    sample the ending nodes (and only those)."""
    state = {"flag": False}
    graph = {"credits": {"check": lambda: state["flag"], "game_terminal": True, "label_trigger": False},
             "act3": {"check": lambda: state["flag"]}}
    ns, events = _progress(graph)
    ns["_vnf_sample_ending_checks"]()   # first observation: the False baseline
    state["flag"] = True                # the card sets the ending flag
    ns["_vnf_sample_ending_checks"]()
    assert [(e["type"], e.get("to") or e.get("node")) for e in events] == [
        ("progress_change", "credits"), ("ending", "credits")]
    ns["_vnf_periodic_progress_check"]()   # the next scheduled sample: same edge
    assert [e["type"] for e in events].count("ending") == 1
    assert [e.get("to") for e in events if e["type"] == "progress_change"] == ["credits", "act3"]


def _sampling_hook(event, thread_is_engine=True):
    import threading
    calls = []
    engine = threading.current_thread() if thread_is_engine else object()
    runtime = NS(_vnf_gameplay_seen=False, _vnf_story_observed=0, _vnf_last_context="in_game",
                 _vnf_auto_advance_active=True)
    ns = load_shim_functions("_vnf_note_gameplay_event", namespace=dict(
        renpy=NS(store=NS(main_menu=False)), _vnf_runtime=runtime,
        _vnf_in_replay=lambda: False, _vnf_in_engine_startup=lambda: False,
        vnf_player=NS(auto_advance_on_start=False), _vnf_enable_auto_advance=lambda: None,
        _vnf_sample_ending_checks=lambda: calls.append(event["type"]),
        _vnf_threading_module=threading, _vnf_client=NS(_engine_thread=engine)))
    ns["_vnf_note_gameplay_event"](event)
    return calls


@pytest.mark.parametrize("event, sampled", [
    ({"type": "narration", "text": "ENDING: AURORA"}, True),
    ({"type": "dialogue", "character": "A", "text": "Goodbye."}, True),
    ({"type": "choice_request", "choices": ["a"]}, False),
    ({"type": "narration", "text": "x", "source": "adapter"}, False),
    ({"type": "narration", "text": "x", "restored_snapshot": True}, False),
])
def test_observed_story_lines_trigger_the_ending_sample(event, sampled):
    assert bool(_sampling_hook(event)) is sampled


def test_the_ending_sample_runs_only_on_the_engine_thread():
    assert _sampling_hook({"type": "narration", "text": "x"}, thread_is_engine=False) == []
