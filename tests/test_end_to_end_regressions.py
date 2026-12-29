"""End-to-end regressions across credentials, waits and the shim.

Credentials and browser guards go through the real CLI token resolver, the
MCP bridge switch and a real HTTP bridge. Waits run a real BridgeClient
against a real bridge. The shim is exercised through its own functions with
engine-shaped stand-ins (behaviour copied from Ren'Py 7.5.2 / 8.5.2). No
game or native process is touched.
"""
from vnflight import navigation_handlers
import os
import re
import time
from argparse import Namespace
from types import SimpleNamespace as NS

import pytest

from vnflight import cli
from session_fixtures import agent_sessions
from vnflight import handlers as h
from vnflight import log_retention
from vnflight.bridge import BridgeHandler
from vnflight.client import BridgeClient
from vnflight.format import build_state_data, format_state_text
from vnflight.mcp import switch_bridge_credential
from test_bridge_http import provisioned_bridge, _assign_slot, SLOT_TOKEN  # noqa: F401
from test_shim_static import load_shim_functions


# ---------------------------------------------------------------- credentials

def test_cli_token_prefers_callers_own_credential_over_stored_admin(agent_sessions, tmp_path):
    from vnflight.lib import ClientState
    first = agent_sessions[0]
    state = ClientState(str(tmp_path / "continuation"))
    state.set_continuation_metadata(first.client.bridge_url, {"admin_token": "shared-admin"})
    state.save()
    args = Namespace(bridge=first.client.bridge_url, _credential_runtime=first.runtime)
    client = cli._make_session(args, state)
    assert client.credential == first.client.credential
    assert client.token != "shared-admin"


def test_switching_bridge_never_carries_the_old_credential(agent_sessions, monkeypatch):
    from vnflight.credentials import CredentialError
    first, second = agent_sessions
    original = first.client.credential
    for key, value in first.environment.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("VNFLIGHT_SLOT_CAPABILITY", original.token)
    with pytest.raises(CredentialError):
        switch_bridge_credential(first.client, second.client.bridge_url, second.runtime.path)
    assert first.client.credential == original
    assert os.environ["VNFLIGHT_SLOT_CAPABILITY"] == original.token
    monkeypatch.delenv("VNFLIGHT_SLOT_CAPABILITY")
    with pytest.raises(CredentialError, match="provisioned"):
        switch_bridge_credential(first.client, second.client.bridge_url, second.runtime.path)
    assert first.client.credential == original
    # Only operator reprovisioning may change the envelope, not a tool argument.
    for key, value in second.environment.items():
        monkeypatch.setenv(key, value)
    switch_bridge_credential(first.client, second.client.bridge_url, second.runtime.path)
    assert first.client.credential == second.client.credential
    assert "VNFLIGHT_SLOT_CAPABILITY" not in os.environ
    for key, value in first.environment.items():
        monkeypatch.setenv(key, value)
    switch_bridge_credential(first.client, first.runtime.binding.bridge_url, first.runtime.path)
    assert first.client.credential == original


def test_browser_origin_must_be_loopback_or_allowed():
    assert BridgeHandler._origin_is_local("127.0.0.1", set())
    assert BridgeHandler._origin_is_local("localhost", set())
    assert BridgeHandler._origin_is_local("[::1]", set())
    assert BridgeHandler._origin_is_local("[::ffff:127.0.0.1]", set())
    assert not BridgeHandler._origin_is_local("[::ffff:128.0.0.1]", set())
    assert not BridgeHandler._origin_is_local("203.0.113.5", set())
    assert not BridgeHandler._origin_is_local("192.168.1.9", set())
    assert BridgeHandler._origin_is_local("deck.lan", {"deck.lan"})


def test_public_origin_and_smuggled_json_content_type_are_refused(provisioned_bridge):
    slot = _assign_slot(provisioned_bridge)
    code, _, _ = provisioned_bridge.post("/%s/command" % slot, {"command": "quit"},
                                  headers={"Origin": "http://203.0.113.5"})
    assert code == 403
    code, _, _ = provisioned_bridge.post("/%s/command" % slot, {"command": "quit"},
                                  content_type="text/plain; x=application/json")
    assert code in (403, 415)
    assert provisioned_bridge.manager.get(slot).pending_commands == []


# ---------------------------------------------------------------- text input

class _Input(object):
    """Input.update_text's content/changed tail, as in 7.5.2 and 8.5.2."""

    def __init__(self, allow=None, exclude="{}", length=None, value=None, changed=None):
        self.content = ""
        self.caret_pos = 0
        self.editable = True
        self.allow, self.exclude, self.length = allow, exclude, length
        self.value = value
        self.changed = changed
        self.action = None

    def update_text(self, new_content, editable, check_size=False):
        old = self.content
        self.editable = editable
        if new_content != old:
            self.content = new_content
            if self.changed:
                self.changed(new_content)


def _input_ns(widget):
    from native_screen_context import install_native_screen_context

    context = NS(current=object())
    owner = NS(widgets={"input": widget})
    delivery = dict(screen="input", screen_layer="screens")
    scope = NS(request_id="shown-input", finished=False, input_timeline=0,
               poll_context=context, poll_location=context.current,
               input_screen_owner=owner, input_delivery=delivery)
    request = NS(request_id=scope.request_id, is_input=True,
                 input_delivery=delivery, poll_scope=scope)

    def get_screen(name, layer=None):
        return owner if (name, layer) == ("input", "screens") else None

    def get_displayable(name, widget_id, layer=None):
        screen = get_screen(name, layer)
        return screen.widgets.get(widget_id) if screen is not None else None

    renpy = NS(game=NS(context=lambda: context),
               display=NS(screen=NS(get_displayable=get_displayable),
                          focus=NS(focus_list=[])),
               exports=NS(get_screen=get_screen, current_interact_type=lambda: "input",
                          restart_interaction=lambda: None))
    ns = load_shim_functions("_vnf_find_input_widget", "_vnf_constrain_input_text",
                            "_vnf_show_input_text",
                            namespace={"renpy": renpy, "vnf_player": NS(enabled=True),
                                       "_vnf_request": request, "_vnf_synthetic_input_req": None,
                                       "_vnf_screen_input_widget": [None]})
    ns["_vnf_runtime"].native_input_scope = scope
    install_native_screen_context(ns)
    return ns


@pytest.mark.parametrize("kwargs,typed,expected", [
    ({}, "Sam", "Sam"),
    ({"allow": "0123456789", "length": 3}, "twenty42x9", "429"),
    ({}, "a{b}c", "abc"),                                  # default exclude "{}"
    ({"allow": re.compile(r"[a-z]")}, "aB1c", "ac"),
    ({"exclude": re.compile(r"\d")}, "r2d2", "rd"),
])
def test_input_text_is_constrained_like_keypresses(kwargs, typed, expected):
    ns = _input_ns(_Input(**kwargs))
    assert ns["_vnf_constrain_input_text"](typed, _Input(**kwargs)) == expected


def test_shown_input_text_runs_the_widgets_changed_callback():
    store = {}
    widget = _Input(changed=lambda text: store.__setitem__("hero", text), length=5)
    ns = _input_ns(widget)
    for n in range(1, 9):  # the hybrid typing animation shows growing prefixes
        assert ns["_vnf_show_input_text"]("Bob1by99"[:n]) is True
    assert widget.content == "Bob1by99"[:5]
    assert store["hero"] == widget.content


# ---------------------------------------------------------------- navigation

def _stub_back_all(monkeypatch, step_results, state):
    steps = iter(step_results)
    monkeypatch.setattr(navigation_handlers, "_run_transport_bounded_command",
                        lambda ctx, name, params, **kw: next(steps))
    monkeypatch.setattr(navigation_handlers, "handle_state", lambda ctx, params: dict(state))
    monkeypatch.setattr(navigation_handlers, "_BACK_ALL_SETTLE_S", 0)


def test_back_all_that_closed_screens_succeeds_through_the_real_handler(monkeypatch, capsys):
    _stub_back_all(monkeypatch, [{"success": True}, {"success": False, "nothing_to_close": True}],
                   {"text": "On Screen:\n  The lab"})
    monkeypatch.setattr(cli, "_make_session", lambda args, state: NS())
    monkeypatch.setattr(cli, "_save_session", lambda s, args, state: None)
    monkeypatch.setattr(cli, "HandlerContext", lambda session, **kw: NS(hooks=NS(
        before_action=None, after_command=None)))
    monkeypatch.setattr(cli, "handle_tool", lambda ctx, name, params: h.handle_back_all(ctx, params))
    rc = cli.cmd_back_all(Namespace(json=False, quiet=False, verbose=False, wait=False,
                                    timeout=None), None)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "Closed 1 overlay." in out and "The lab" in out


def test_back_all_refusal_still_fails(monkeypatch):
    _stub_back_all(monkeypatch, [{"success": False, "error": "Custom screen."}], {"text": ""})
    out = h.handle_back_all(NS(hooks=NS(before_action=None, after_command=None)), {})
    assert out["success"] is False and out["stopped_by"] == "failure"


def _executor(run, name, events):
    class JumpOut(Exception):
        pass

    class EndInteraction(Exception):
        pass

    action = object()
    context = NS(rollback=True)
    ns = load_shim_functions(
        "_vnf_execute_native_action_once", "_vnf_finish_native_command",
        "_vnf_story_advance_block_reason", "_vnf_queue_native_command",
        namespace=dict(
            vnf_player=NS(enabled=True), _vnf_time=time,
            _vnf_has_modal_overlay=lambda: False,
            _vnf_request=NS(request_id=None), _vnf_current_menu_context=[None],
            _vnf_autoskip=NS(pause_reasons=[]),
            _vnf_runtime=NS(_vnf_native_action_queue=None,
                            _vnf_active_call_screen_name=None,
                            native_command_pending=None,
                            _vnf_back_pending=None, _vnf_pending_click_action=None,
                            _vnf_native_menu_entries=[], _vnf_pending_click=None,
                            say_owner=dict(context=context, interactive=True, shown=True,
                                           shown_serial=1),
                            _vnf_last_shim_action_time=None),
            _vnf_shim_resolved_flag=[False],
            _vnf_EndInteraction=EndInteraction, _VNF_CONTROL_EXCEPTIONS=(JumpOut,),
            _VNF_LOAD_SUCCESS_EXCEPTIONS=(JumpOut,),
            _vnf_is_load_success_exception=lambda e: False,
            _vnf_client=NS(push_event_sync=events.append, push_event=events.append),
            _vnf_remember_command_result=lambda *a: None, _register_periodic=lambda *a: None,
            # Ren'Py 6.99.0-6.99.8 export no renpy.run.
            renpy=NS(game=NS(JumpOutException=JumpOut, context=lambda: context),
                     config=NS(rollback_enabled=True, layers=['screens'], top_layers=[]),
                     exports=NS(scene_lists=lambda: NS(layers={'screens': []}), can_rollback=lambda: True,
                                                                current_interact_type=lambda: 'say'),
                     store=NS(main_menu=False, _last_say_what="Story text"),
                     display=NS(behavior=NS(run=run)))))
    kind = "rollback" if name in ("rewind", "rollback", "backward", "story_back") else name
    assert ns["_vnf_queue_native_command"](name, {"nonce": "n-1"}, action, kind=kind) is None
    assert ns["_vnf_runtime"]._vnf_native_action_queue is action
    return ns


def test_rewind_the_engine_declines_reports_failure_not_applied():
    # 7.5.2: can_rollback() only checks rollback_limit > 0, then log.rollback()
    # prints "Not rolling back" and returns normally.
    events = []
    ns = _executor(lambda action: None, "rewind", events)
    ns["_vnf_execute_native_action_once"]()
    results = [e for e in events if e.get("nonce") == "n-1"]
    assert [e["success"] for e in results] == [False]
    assert "Nothing was rolled back" in results[0]["error"]


@pytest.mark.parametrize("blocker,reason", [
    ("game", "rollback_disabled_by_game"),
    ("store", "menu_blocks_rollback"),
    ("context", "context_blocks_rollback"),
    ("exception", "exception_screen"),
])
def test_rewind_execution_recheck_preserves_its_reason(blocker, reason):
    events, ran = [], []
    ns = _executor(ran.append, "rewind", events)
    renpy = ns["renpy"]
    if blocker == "game":
        renpy.config.rollback_enabled = False
    elif blocker == "store":
        renpy.store._rollback = False
    elif blocker == "context":
        renpy.game.context().rollback = False
    else:
        renpy.exports.get_screen = lambda name: object() if name == "_exception" else None
    ns["_vnf_execute_native_action_once"]()
    receipts = [row for row in events if row.get("nonce") == "n-1"]
    assert len(receipts) == 1
    assert receipts[0]["success"] is False and receipts[0]["reason"] == reason
    assert not ran
    if blocker == "store":
        assert "Repeating rewind will not bypass it" in receipts[0]["error"]


def test_native_actions_run_without_renpy_run_on_old_engines():
    events, ran = [], []
    ns = _executor(lambda action: ran.append(action), "advance", events)
    action = ns["_vnf_runtime"]._vnf_native_action_queue
    assert not hasattr(ns["renpy"], "run")
    ns["_vnf_execute_native_action_once"]()
    ns["_vnf_execute_native_action_once"]()
    assert ran and [e["success"] for e in events if e.get("nonce") == "n-1"] == [True]
    assert ran == [action]


def test_cmd_rollback_goes_through_rewind_checks():
    events = []
    ns = load_shim_functions(
        "_vnf_cmd_rollback", "_vnf_cmd_rewind", "_vnf_rewind_refusal_reason",
        namespace=dict(
            _vnf_client=NS(push_event=events.append), _vnf_is_legacy=True, _vnf_text=str,
            _vnf_queue_native_command=lambda *a: pytest.fail("must not run a rollback"),
            Rollback=object,
            renpy=NS(exports=NS(can_rollback=lambda: False),
                     config=NS(rollback_enabled=False))))
    ns["_vnf_cmd_rollback"]("rollback", {})
    assert events and events[0]["success"] is False
    assert events[0]["reason"] == "rollback_disabled_by_game"


def test_auto_skip_resolve_waits_while_a_game_menu_is_on_top():
    ended = []

    story_context, menu_context = object(), object()
    contexts = [story_context]
    ns = load_shim_functions("_vnf_periodic_auto_resolve", "_vnf_observe_legacy_menu",
        "_vnf_choice_return_value", namespace={
        "vnf_player": NS(enabled=True, auto_skip_single_choice=True, choice_highlight_delay=0.5, scrape_visible_list=None,
                         scrape_screens_delay=0.1),
        "_vnf_time_monotonic": lambda: 5.0,
        "_vnf_request": NS(), "_vnf_unblock_mouse": lambda: None,
        "_vnf_move_mouse": lambda x, y: None, "_vnf_time": NS(time=lambda: 0),
        "renpy": NS(config=NS(screen_width=1280, screen_height=720,
                              layers=['screens'], top_layers=[]),
                    exports=NS(end_interaction=ended.append, get_screen=lambda name:None,
                               scene_lists=lambda: NS(layers={'screens': []})),
                    game=NS(contexts=contexts, context=lambda: contexts[-1])),
        "_vnf_highlight_choice": lambda i, **kwargs: None,
        "_vnf_runtime": NS(active_menu_serial=1, timeline_serial=2),
        "_vnf_last_shim_action_time": None,
    })
    # Use the production state class: its owner/timeline/context and pacing
    # fields travel together when a story menu arms deferred resolution.
    state = ns['_vnf_autoskip']
    state.resolve_value = 7
    state.resolve_owner = 1
    state.resolve_timeline = 2
    state.resolve_context = story_context
    state.resolve_after = 1.0
    state.resolve_depth = 1
    state.highlighted = True
    state.ready = True
    state.resolve_choices = [{"index": 1, "label": "Continue"}]
    state.resolve_value_map = {1: 7}
    items, location = (("Continue", 7),), ("owned-story.rpy", 100)
    state.resolve_native_input = (1, 2, story_context, 1, (), None)
    state.resolve_menu = dict(native_input=state.resolve_native_input,
        choices=state.resolve_choices, value_map=state.resolve_value_map,
        frame=dict(items=items, location=location, legacy_rendered=False, sdk_renderer=True,
                   resolved_by=None, index=None))
    ns['_vnf_observe_legacy_menu'](items, location=location)
    assert state.resolve_menu['frame']['legacy_rendered']
    contexts.append(menu_context)  # History/Save opens over the rendered menu.
    ns["_vnf_periodic_auto_resolve"]()
    assert ended == [] and state.resolve_value == 7 and not state.resolved_flag
    assert not state.ready
    contexts.pop()  # the History/Save menu closed
    ns["_vnf_periodic_auto_resolve"]()
    assert ended == [7] and state.resolved_flag


# ---------------------------------------------------------------- recovery

def _hung_act(fx):
    slot = _assign_slot(fx)
    state = fx.manager.get(slot)
    state.set_pending_request(dict(type="choice_request", id="menu", choices=["Go"]))
    assert state.submit_command_with_ack(dict(name="act", args=dict(index=1), nonce="lost",
                                              reset_generation=state.reset_generation))[0]
    state.consume_command()
    state._act_transactions["lost"]["dispatched_at"] -= state._ACTION_LEASE_TTL + 1
    return slot


def _client_tracking(fx, slot):
    client = BridgeClient("http://127.0.0.1:%s" % fx.port, credential=fx.clients[slot].credential)
    if isinstance(client._active_action_nonces, list):
        client._active_action_nonces.append("lost")
    else:
        client._active_action_nonces.add("lost")
    client._action_nonce_started["lost"] = time.time()
    return client


def test_plain_wait_returns_recovery_guidance_without_waiting_out_the_timeout(provisioned_bridge):
    client = _client_tracking(provisioned_bridge, _hung_act(provisioned_bridge))
    started = time.time()
    out = h.handle_wait(h.HandlerContext(client), {"timeout": 8})
    assert time.time() - started < 5
    assert out.get("recovery_required") is True


def test_explicit_nonce_wait_keeps_waiting_for_that_receipt(provisioned_bridge):
    client = _client_tracking(provisioned_bridge, _hung_act(provisioned_bridge))
    started = time.time()
    h.handle_wait(h.HandlerContext(client), {"action_nonce": "lost", "timeout": 3})
    assert time.time() - started >= 2.5


def test_late_failed_receipt_clears_recovery_flags():
    out = {"ok": False, "success": False, "recovery_required": True, "outcome_unconfirmed": True,
           "retry_safe": False, "reason": "shim_result_unconfirmed", "error": "Recover delivery..."}
    h._apply_transaction_to_output(out, {"action_nonce": "lost", "transaction_state": "failed",
                                         "error": "Target was not on screen."})
    assert "recovery_required" not in out and "outcome_unconfirmed" not in out
    assert out["success"] is False and out["error"] == "Target was not on screen."


# ---------------------------------------------------------------- story merge

def test_snapshot_line_is_anchored_after_the_story_it_follows():
    previous = [{"channel": "text", "text": "...", "_bridge_seq": 1, "occurrence_ids": ["a"]},
                {"channel": "text", "text": "A", "_bridge_seq": 2, "occurrence_ids": ["b"]},
                {"channel": "text", "text": "...", "_bridge_seq": 3, "occurrence_ids": ["c"]}]
    merged = h._merge_followup_story_sections(previous, [{"channel": "text", "text": "A\nX\n..."}])
    assert [s["text"] for s in merged] == ["...", "A", "X", "..."]


# ---------------------------------------------------------------- inventory

def _state(inventory):
    return build_state_data({"status": "waiting_for_input", "context": {"context": "in_game"},
                             "gameplay_seen": True,
                             "game_state": {"inventory": inventory, "stats": {"hp": 3}}})


def test_inventory_shows_quantities_and_hides_items_not_held():
    data = _state([{"name": "Potion", "quantity": 5}, {"name": "Key", "quantity": 0},
                   {"name": "Map", "quantity": 1}])
    assert data["inventory"] == ["Potion x5", "Map"]
    # The inventory is info's; state's status line is the adapter's summary only.
    assert "Potion" not in str(format_state_text(data, verbose=False))


@pytest.mark.parametrize("inventory,expected", [
    ([["Sword", 2]], ["Sword x2"]),
    (["Rope", "Lamp"], ["Rope", "Lamp"]),
    ([("Gem", 0), "Coin"], ["Coin"]),
])
def test_inventory_accepts_any_item_shape(inventory, expected):
    assert _state(inventory)["inventory"] == expected


def test_transcript_renders_string_inventory_items():
    from vnflight.format import format_event
    text = format_event({"type": "choice_request", "id": "r1", "choices": ["Go"],
                         "full_items": [{"label": "Go"}], "inventory": ["Rope", "Lamp"]},
                        colour=False)
    assert "Rope" in text and "Lamp" in text


# ---------------------------------------------------------------- log retention

def test_retention_prunes_only_logs_vnflight_recorded(tmp_path, monkeypatch):
    monkeypatch.delenv("VNFLIGHT_LOG_RETENTION", raising=False)
    monkeypatch.setitem(log_retention.LOG_RETENTION_LIMITS, "playthrough_", (2, 10 ** 9))
    old = tmp_path / "playthrough_before_retention.jsonl"
    old.write_text("x")
    os.utime(old, (1, 1))
    now = time.time()
    names = []
    for i in range(4):
        p = tmp_path / ("playthrough_%d.jsonl" % i)
        p.write_text("y")
        os.utime(p, (now - 3 * 86400 + i, now - 3 * 86400 + i))
        log_retention.note_owned_log(str(p))
        names.append(p.name)
    live = tmp_path / "playthrough_live.jsonl"
    live.write_text("z")
    log_retention.note_owned_log(str(live))
    removed = log_retention.prune_owned_logs(str(tmp_path), force=True)
    assert sorted(removed) == sorted(names[:3])
    assert old.exists() and live.exists() and (tmp_path / names[3]).exists()
