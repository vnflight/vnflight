"""Held timer authority survives the native menu's first request publication."""
import ast
import copy
import textwrap

import pytest

from test_shim_static import SHIM, parse_shim_python, function_node
from test_timed_choices import decision_timer
from vnflight.bridge import GameState
from vnflight.decision import interaction_fingerprint


def menu_publication(q):
    # Execute the actual menu collection block, including synthetic controls.
    # No ordinary screen widgets are needed for the recorded timer-only case.
    source = SHIM.read_text(encoding="utf-8")
    begin = source.index("                        # Publish the same proven timer")
    end = source.index("                        # Separate back into choices", begin)
    seen = []
    def identity_transform(actions, context):
        seen.append([row["source"] for row in actions])
        return actions
    q.ns.update(_menu_screen_buttons=[], _menu_choice_dicts=[dict(
        label="Do not pick the checkpoint timer", index=1)],
        _menu_modal_screens=[], _choice_menu=None,
        _vnf_action_transforms=[(0, identity_transform)])
    exec(compile(textwrap.dedent(source[begin:end]), str(SHIM), "exec"), q.ns)
    assert seen and seen[0][0] == "choice"
    rows = q.ns["_vnf_build_interactions"](q.ns["_at_actions"])
    return [row for row in rows if row["source"] == "button"]



def publication(q, rows):
    actions, _ = q.ns["_vnf_build_action_list"]([], rows, [])
    return q.ns["_vnf_build_interactions"](actions)



def setup(engine="6.99.4"):
    q = decision_timer(engine)
    tree = parse_shim_python()
    nodes = [function_node(tree, name) for name in (
        "_vnf_build_action_list", "_vnf_apply_action_transforms",
        "_vnf_categorize_action", "_vnf_build_interactions", "_vnf_normalize_quotes")]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SHIM), "exec"), q.ns)
    q.ns["_VNF_STANDARD_CHOICE_KEYS"] = frozenset({"label", "disabled", "caption", "index"})
    q.ns["_VNF_QUOTE_MAP"] = {}
    q.runtime._vnf_pipeline_shared = {}
    q.runtime.action_binding_rows = {}
    q.runtime.action_binding_serial = 0
    q.render(0)
    q.tick(0)
    bridge = GameState()
    first = publication(q, q.ns["_vnf_timed_rows"]())
    bridge.push_event(dict(type="game_state", interactions=first,
        choice_request_id=None, interaction_owner="3:4", timeline_serial=3,
        timed_choice=q.ns["_vnf_timed_metadata"]()))
    with bridge._lock:
        binding = bridge._decision_binding_locked()
    command = dict(name="act", nonce="owned-timer-act", args=dict(
        label="Let the time run out", decision_kind="target", decision=binding,
        expected_interaction=interaction_fingerprint(first[0])))
    assert bridge._act_decision_current_locked(command, require_binding=True)
    return q, bridge, command, first


def request(bridge, rows, **extra):
    choice = dict(id="1", display_label="Do not pick the checkpoint timer",
                  source="choice", type="choice", choice_index=1)
    bridge.set_pending_request(dict(type="choice_request", id="request",
        choices=[dict(id="1", label=choice["display_label"])],
        interactions=[choice] + rows, interaction_owner="3:4", timeline_serial=3,
        **extra))


@pytest.mark.parametrize("engine", ["6.99.4", "7.5.2"])
def test_timer_release_remains_bound_across_first_menu_request_and_matching_scrape(engine):
    q, bridge, command, first = setup(engine)
    menu = menu_publication(q)
    assert interaction_fingerprint(menu[0]) == interaction_fingerprint(first[0])
    request(bridge, menu)
    assert bridge._act_decision_current_locked(command, require_binding=True)
    later = publication(q, q.ns["_vnf_timed_rows"]())
    assert later == first
    bridge.push_event(dict(type="game_state", interactions=later,
        choice_request_id="request", interaction_owner="3:4", timeline_serial=3))
    assert bridge._act_decision_current_locked(command, require_binding=True)
    q.ns["_vnf_timed_rows"]()[0]["_action_obj"]()
    assert q.ns["_vnf_timed_metadata"]()["released"] is True
    assert q.ns["_vnf_timed_rows"]() == []


@pytest.mark.parametrize("change", ["replacement", "withdrawal", "timeline", "owner", "duplicate", "binding", "missing_frame", "context", "real_time", "removed_from_rendered_root"])
def test_old_release_cannot_survive_changed_or_missing_authority(change):
    q, bridge, command, first = setup()
    if change == "replacement":
        previous = q.ns["_vnf_timed_metadata"]()["id"]
        q.runtime.rewind_interact_scope = dict(kind="menu", context=q.context)
        q.render(0)
        assert q.ns["_vnf_timed_metadata"]()["id"] != previous
    elif change == "withdrawal":
        q.ns["_vnf_timed_rows"]()[0]["_action_obj"]()
    elif change == "timeline":
        q.runtime.timeline_serial += 1
        q.render(0)
    elif change == "missing_frame":
        q.runtime.key_event_frame = None
    elif change == "context":
        q.p.renpy.game.context = lambda: object()
    elif change == "real_time":
        q.player.timed_choices = "real_time"
    elif change == "removed_from_rendered_root":
        # A native event root which no longer contains the held timer.
        q.runtime.key_event_frame = (object(), q.context, q.runtime.timeline_serial)
    rows = menu_publication(q)
    if change == "duplicate":
        rows += copy.deepcopy(rows)
    if change == "binding":
        rows[0]["binding_revision"] += 1
    request(bridge, rows)
    if change == "owner":
        bridge._shim_interaction_owner = "3:5"
    assert not bridge._act_decision_current_locked(command, require_binding=True)


def test_withdrawn_timer_occurrence_is_not_resurrected_by_same_row():
    q, bridge, command, first = setup()
    request(bridge, [])
    assert not bridge._act_decision_current_locked(command, require_binding=True)
    request(bridge, first)
    assert not bridge._act_decision_current_locked(command, require_binding=True)


@pytest.mark.parametrize("stage", ["first", "matching", "delayed"])
def test_menu_resolution_withdraws_timer_from_display_and_dispatch(stage):
    q, bridge, command, first = setup()
    request(bridge, menu_publication(q))
    frame = dict(type="game_state", interactions=first, choice_request_id="request",
                 interaction_owner="3:4", timeline_serial=3, timed_choice=q.ns["_vnf_timed_metadata"]())
    if stage == "matching":
        bridge.push_event(frame)
    command["reset_generation"] = bridge.reset_generation
    command["args"]["decision"] = bridge.get_state()["decision"]
    assert bridge._act_decision_current_locked(command, require_binding=True)
    bridge.push_event(dict(type="choice_resolved", request_id="request",
                           label="Do not pick the checkpoint timer", timeline_serial=3))
    if stage == "delayed":
        bridge.push_event(frame)
    assert not bridge._act_decision_current_locked(command, require_binding=True)
    assert not bridge.get_state()["game_state"].get("timed_choice")
    assert not bridge.get_state()["decision"]["target_occurrences"]
    assert not bridge.submit_command_with_ack(command)[0]
    assert bridge.consume_command() is None


@pytest.mark.parametrize("change", ["owner", "timeline", "binding"])
def test_an_unrelated_early_timer_is_not_withdrawn(change):
    q, bridge, _, first = setup()
    menu = menu_publication(q)
    if change == "binding":
        menu[0]["binding_revision"] += 1
    else:
        bridge.push_event(dict(type="game_state", interactions=first, choice_request_id=None,
                               interaction_owner="3:5" if change == "owner" else "3:4",
                               timeline_serial=2 if change == "timeline" else 3,
                               timed_choice=q.ns["_vnf_timed_metadata"]()))
    request(bridge, menu)
    bridge.push_event(dict(type="choice_resolved", request_id="request", timeline_serial=3))
    assert bridge.get_state()["game_state"]["timed_choice"]["held"]


@pytest.mark.parametrize("ending", ["choice_resolved", "choice_withdrawn"])
@pytest.mark.parametrize("delayed", [False, True])
def test_menu_end_retires_a_timer_on_an_earlier_wire_id(ending, delayed):
    q, bridge, command, first = setup()
    request(bridge, menu_publication(q))
    frame = dict(type="game_state", interactions=first, choice_request_id="request",
                 interaction_owner="3:4", timeline_serial=3, timed_choice=q.ns["_vnf_timed_metadata"]())
    if not delayed:
        bridge.push_event(frame)
    original = dict(bridge.pending_request)
    bridge.set_pending_request(dict(original, id="new", logical_request_id="request",
                                    reissued_from_request_id="request", reissue_root_request_id="request"))
    assert bridge._act_decision_current_locked(command, require_binding=True)
    bridge.push_event(dict(type=ending, request_id="new", timeline_serial=3))
    if delayed:
        bridge.push_event(frame)
    state = bridge.get_state()
    assert not state["game_state"].get("timed_choice")
    command["reset_generation"] = bridge.reset_generation
    command["args"]["decision"] = state["decision"]
    assert not bridge.submit_command_with_ack(command)[0]
    assert bridge.consume_command() is None
    bridge.set_pending_request(original)
    assert bridge.pending_request is None
