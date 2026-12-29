"""Load application and coherent frame readiness are separate boundaries."""
from format_helpers import patch_text_interface
from argparse import Namespace
import copy

import pytest
from in_memory_bridge_transport import InMemoryBridgeTransport, SimulatedTransportClock
from vnflight.client import BridgeClient
from vnflight import (
    act_settle,
    bridge as bridge_mod,
    cli,
    client as client_mod,
    format as fmt_mod,
    handlers,
    presentation_lane,
    settle,
)
from vnflight.lib import ClientState


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    from clock_helpers import FULL_HOST_CLOCK_MODULES, install_clock

    return install_clock(monkeypatch, SimulatedTransportClock(), FULL_HOST_CLOCK_MODULES)


def _now():
    return client_mod.time.monotonic()


def frame(*, ready=False, applied=True, nonce="load", restore_id="restore", rows=(), generation=2):
    return {"instance_id": "bridge", "reset_generation": generation,
            "event_counter": max([10] + [r.get("_seq", 0) for r in rows]),
            "transcript": list(rows), "pending_request": {"id": "menu", "type": "choice_request", "choices": ["Stay"]},
            "restoration": {"restore_id": restore_id, "command_nonce": nonce,
                            "boundary_seq": 11, "ready": ready, "ready_seq": 15 if ready else None,
                            "instance_id": "bridge", "reset_generation": generation, "applied": applied}}


def reader(monkeypatch, c, frames):
    from test_handlers import _state_with_decision
    frames = list(frames)
    last = frames[-1]
    def get(*args, **kwargs):
        nonlocal last
        if frames:
            last = frames.pop(0)
        result = copy.deepcopy(last)
        result.setdefault('command_replay_epoch', 0)
        since = int(kwargs.get("params", {}).get("since", 0))
        result["transcript"] = [r for r in result.get("transcript", []) if r.get("_seq", 0) > since]
        return 200, _state_with_decision(result)
    monkeypatch.setattr(c, "_get", get)


def client():
    c = BridgeClient("http://localhost:1")
    c.instance_id = "bridge"
    c._instance_reset_generation = 2
    c.cursor = 10
    c._pending_load = {"nonce": "load", "instance_id": "bridge", "start_seq": 10,
                       "args": {"slot": "checkpoint"}}
    return c


def test_load_keeps_fresh_story_between_begin_and_ready(monkeypatch):
    c = client()
    c._prefetched_events = [{"type": "narration", "text": "old", "_seq": 3}]
    reader(monkeypatch, c, [
        frame(rows=[{"type": "game_resumed", "reason": "load", "_seq": 11}]),
        frame(rows=[{"type": "narration", "text": "fresh after_load", "_seq": 12},
                    {"type": "narration", "text": "snapshot", "restored_snapshot": True, "_seq": 13}]),
        frame(ready=True, rows=[{"type": "load_ready", "_seq": 15}])])
    result = c._wait_load_ready("load", 1)
    assert result["success"] and result["presentation_ready"]
    assert result["_load_boundary"] == 11
    c.reconcile_after_load(result)
    assert [e["text"] for e in c._prefetched_events if e.get("type") == "narration"] == ["fresh after_load"]


@pytest.mark.parametrize("evidence", ["receipt", "lifecycle", "generation", "pending"])
def test_no_early_load_success(monkeypatch, evidence):
    c = client()
    state = frame(applied=evidence == "receipt")
    if evidence == "receipt":
        state["transcript"] = [{"type": "command_result", "command": "load", "nonce": "load",
                                "success": True, "restore_id": "restore", "_seq": 12}]
    elif evidence == "lifecycle":
        state["transcript"] = [{"type": "game_resumed", "reason": "load", "_seq": 11}]
    elif evidence == "generation":
        state["reset_generation"] = 3
    reader(monkeypatch, c, [state])
    result = c._wait_command_result("load", timeout=.02)
    assert result["success"] is False
    assert result["presentation_ready"] is False
    assert c._pending_load["nonce"] == "load"


def test_ready_without_matching_application_does_not_confirm(monkeypatch):
    c = client()
    reader(monkeypatch, c, [frame(ready=True, applied=False)])
    result = c._wait_load_ready("load", .02)
    assert result["success"] is False


def test_failed_load_preserves_old_story(monkeypatch):
    c = client()
    c._prefetched_events = [{"type": "narration", "text": "old", "_seq": 3}]
    state = {"instance_id": "bridge", "reset_generation": 2, "transcript": [
        {"type": "command_result", "command": "load", "nonce": "load", "success": False,
         "error": "Corrupt save", "_seq": 12}]}
    reader(monkeypatch, c, [state])
    assert c._wait_load_ready("load", .2)["error"] == "Corrupt save"
    assert c._prefetched_events[0]["text"] == "old"
    assert c._pending_load is None


def test_pending_load_retry_observes_without_post(monkeypatch):
    c = client()
    reader(monkeypatch, c, [frame(ready=True)])
    monkeypatch.setattr(c, "_send_command", lambda *a, **k: pytest.fail("Load re-executed"))
    assert c.command("load", slot="checkpoint", _nonce="load", _deadline=_now() + .2)["presentation_ready"]


@pytest.mark.parametrize("change", ["instance", "restoration"])
def test_pending_load_refuses_superseding_timeline(monkeypatch, change):
    c = client()
    state = frame(ready=True, nonce="other", restore_id="other")
    if change == "instance":
        state["instance_id"] = "replacement"
    reader(monkeypatch, c, [state])
    result = c._wait_load_ready("load", .2)
    assert result["reason"] == ("load_instance_changed" if change == "instance" else "load_superseded")
    assert c._pending_load is None


def test_native_restoration_hides_incomplete_controls():
    data = handlers._build_decision_state_data(frame(nonce=None))
    assert not data.get("pending") and not data.get("buttons")
    assert data["_restoration"]["ready"] is False


def test_pending_load_checkpoint_keeps_cross_batch_boundary(monkeypatch, tmp_path):
    c = client()
    reader(monkeypatch, c, [frame(rows=[{"type": "narration", "text": "fresh", "_seq": 12}])])
    assert not c._wait_load_ready("load", .02)["success"]
    store = ClientState(str(tmp_path))
    cli._save_session(c, Namespace(), store)
    saved = ClientState(str(tmp_path)).data[c.bridge_url]
    assert saved["pending_load"]["boundary_seq"] == 11
    d = client()
    d._pending_load = saved["pending_load"]
    d._prefetched_events = ClientState(str(tmp_path)).get_deferred_events(c.bridge_url)
    d.cursor = c.cursor
    reader(monkeypatch, d, [frame(ready=True)])
    monkeypatch.setattr(d, "_send_command", lambda *a, **k: pytest.fail("Load re-executed"))
    result = d.command("load", _nonce="load", _deadline=_now() + .2)
    assert result["_load_boundary"] == 11
    assert [e["text"] for e in d._prefetched_events if e.get("type") == "narration"] == ["fresh"]

def test_resumed_observer_recovers_failure_behind_cursor(monkeypatch):
    c = client()
    c.cursor = 20
    reader(monkeypatch, c, [{"instance_id": "bridge", "reset_generation": 2, "transcript": [
        {"type": "command_result", "command": "load", "nonce": "load", "success": False,
         "error": "Corrupt save", "_seq": 12}]}])
    assert c._wait_load_ready("load", .2)["error"] == "Corrupt save"


def test_cli_restores_pending_load_across_expected_generation_change(monkeypatch, tmp_path):
    c = client()
    c._instance_reset_generation = 1
    state = ClientState(str(tmp_path))
    cli._save_session(c, Namespace(), state)
    monkeypatch.setattr(BridgeClient, "state", lambda self: frame(ready=True))
    args = Namespace(bridge=c.bridge_url, target_slot=None, token=None)
    monkeypatch.setattr(cli, "_select_cli_session", lambda *args: BridgeClient(c.bridge_url))
    restored = cli._make_session(args, ClientState(str(tmp_path)))
    assert restored._pending_load["nonce"] == "load"
    reader(monkeypatch, restored, [frame(ready=True)])
    monkeypatch.setattr(restored, "_send_command", lambda *a, **k: pytest.fail("Load re-executed"))
    assert restored.command("load", _nonce="load", _deadline=_now() + .2)["success"]


@pytest.mark.parametrize('entry', ['client', 'cli'])
@pytest.mark.parametrize('change', [None, 'instance', 'nonce', 'generation', 'boundary',
                                   'restore_id', 'invalidated', 'missing'])
def test_same_instance_load_is_observed_before_any_new_submission(monkeypatch, tmp_path, entry, change):
    c = client()
    c._instance_reset_generation = 1
    c._pending_load['restore_id'] = 'restore'
    live = frame(ready=True)
    if change == 'instance':
        live['instance_id'] = live['restoration']['instance_id'] = 'replacement'
    elif change == 'nonce':
        live['restoration']['command_nonce'] = 'other-load'
    elif change == 'generation':
        live['restoration']['reset_generation'] = 1
    elif change == 'boundary':
        live['restoration']['boundary_seq'] = None
    elif change == 'restore_id':
        live['restoration']['restore_id'] = 'other-restoration'
    elif change == 'invalidated':
        live['restoration_invalidations'] = [{'command_nonce': 'load'}]
    elif change == 'missing':
        live.pop('restoration')
    if entry == 'cli':
        store = ClientState(str(tmp_path))
        cli._save_session(c, Namespace(), store)
        selected = BridgeClient(c.bridge_url)
        reader(monkeypatch, selected, [live])
        monkeypatch.setattr(cli, '_select_cli_session', lambda *args: selected)
        c = cli._make_session(Namespace(bridge=c.bridge_url, target_slot=None, token=None),
                              ClientState(str(tmp_path)))
    else:
        c._observe_instance(live)
    retired = ('instance', 'nonce', 'invalidated', None)
    assert (c._pending_load is not None) is (change not in retired)
    if change not in retired:
        assert c._pending_load['nonce'] == 'load'
        reader(monkeypatch, c, [live])
        monkeypatch.setattr(c, '_send_command', lambda *a, **k: pytest.fail('Load re-executed'))
        result = c.command('load', _nonce='load', _deadline=_now() + .02)
        assert result['success'] is (change is None)
        if change in {'generation', 'boundary', 'missing'}:
            assert result['mutation_may_have_applied']
            assert c._pending_load['nonce'] == 'load'
        elif change is not None:
            assert result['reason'] in {'load_superseded', 'load_identity_changed'}
            assert c._pending_load is None


def test_explicit_rebind_clears_pending_load_even_after_matching_restoration():
    c = client()
    c._instance_reset_generation = 1
    c._observe_instance(frame(ready=True))
    assert c._pending_load is None  # A normal state read retires a completed load.
    c.reset_binding()
    assert c._pending_load is None

@pytest.mark.parametrize("sameness", ["seen", "raw"])
def test_load_response_binds_restored_controls_for_immediate_number(monkeypatch, sameness):
    monkeypatch.setenv("VNFLIGHT_ACT_SAMENESS", sameness)
    c = client()
    state = frame(ready=True)
    state["pending_request"]["choices"] = ["Stay", "Leave"]
    state["status"] = "waiting_for_input"
    state["game_state"] = {"interactions": [
        {"id": str(i), "type": "choice", "source": "choice", "choice_index": i,
         "display_label": label, "action_strs": ["Return value=" + label]}
        for i, label in enumerate(["Stay", "Leave"], 1)]}
    reader(monkeypatch, c, [state])
    monkeypatch.setattr(c, "screen", lambda **kwargs: {})
    ctx = handlers.HandlerContext(c)
    result = handlers.handle_load(ctx, {"slot": "checkpoint", "command_nonce": "load", "_transport_deadline": _now() + 1})
    assert "Leave" in result["pending"]
    assert c.last_request_id == "menu"
    submissions = []
    def submit(target, **kwargs):
        submissions.append((target, kwargs))
        return {"ok": True, "success": True, "transaction_state": "settled", "resolved_as": "choice"}
    monkeypatch.setattr(c, "act_transaction", submit)
    acted = handlers.handle_act(ctx, {"target": "2", "wait": False})
    assert not acted.get("_stale_numeric_act"), acted
    assert len(submissions) == 1
    kwargs = submissions[0][1]
    if sameness == "raw":
        assert kwargs["expected_snapshot"] is not None
    else:
        # Seen binds the chosen row by identity: request, occurrence, binding.
        assert kwargs["expected_decision"]["request_id"] == "menu"
        assert kwargs["expected_interaction"]["display_label"] == "Leave"

def test_load_delivers_fresh_after_load_once_before_restored_controls(monkeypatch):
    c = client()
    state = frame(ready=True, rows=[{"type": "narration", "text": "Fresh after-load consequence.", "_seq": 12}])
    state["status"] = "waiting_for_input"
    reader(monkeypatch, c, [state])
    monkeypatch.setattr(c, "screen", lambda **kwargs: {})
    ctx = handlers.HandlerContext(c)
    loaded = handlers.handle_load(ctx, {"slot": "checkpoint", "command_nonce": "load", "_transport_deadline": _now() + 1})
    assert loaded.get("text", "").count("Fresh after-load consequence.") == 1
    assert "Stay" in loaded["pending"]
    assert not [e for e in c._prefetched_events if e.get("text") == "Fresh after-load consequence."]
    waited = handlers.handle_wait(ctx, {"timeout": .05})
    assert "Fresh after-load consequence." not in waited.get("text", "")

@pytest.mark.parametrize("explicit", [False, True])
def test_pending_load_refuses_changed_slot(monkeypatch, explicit):
    c = client()
    c._pending_load["args"] = {"slot": "first"}
    reader(monkeypatch, c, [frame(ready=False)])
    monkeypatch.setattr(c, "_send_command", lambda *a, **k: pytest.fail("Load re-executed"))
    result = c.command("load", slot="second", _nonce="load" if explicit else None)
    assert result["reason"] == "load_in_progress"


@pytest.mark.parametrize("retained", [None, {}, {"slot": None}])
def test_pending_load_without_payload_proof_allows_only_nonce_observation(monkeypatch, retained):
    c = client()
    c._pending_load["args"] = retained
    reader(monkeypatch, c, [frame(ready=True)])
    monkeypatch.setattr(c, "_send_command", lambda *a, **k: pytest.fail("Load re-executed"))
    result = c.command("load", slot="checkpoint", _nonce="load", _deadline=_now() + .2)
    assert result["reason"] == "load_in_progress"
    assert c._pending_load is not None
    assert c.command("load", _nonce="load", _deadline=_now() + .2)["success"]


def test_load_post_503_retains_observation_and_never_reexecutes(monkeypatch):
    c = client()
    c._pending_load = None
    reader(monkeypatch, c, [{"instance_id": "bridge", "reset_generation": 2, "event_counter": 10}])
    posts = []
    def post(*args, **kwargs):
        posts.append(args)
        return 503, {"error": "Response lost after enqueue"}
    monkeypatch.setattr(c, "_post", post)
    first = c.command("load", slot="first", _fresh_nonce="load", _deadline=_now() + .5)
    assert first["acceptance_unknown"]
    assert c._pending_load["nonce"] == "load"
    reader(monkeypatch, c, [frame(ready=True)])
    assert c.command("load", _nonce="load", _deadline=_now() + .5)["success"]
    assert len(posts) == 1


def test_observed_restoration_erasure_retires_pending_load(monkeypatch):
    c = client()
    reader(monkeypatch, c, [frame()])
    assert not c._wait_load_ready("load", .02)["success"]
    reader(monkeypatch, c, [{"instance_id": "bridge", "reset_generation": 3, "restoration": None}])
    assert c._wait_load_ready("load", .2)["reason"] == "load_superseded"
    assert c._pending_load is None


def test_rollback_before_first_observation_supersedes_load(monkeypatch):
    c = client()
    reader(monkeypatch, c, [{"instance_id": "bridge", "reset_generation": 3, "restoration": None,
                            "transcript": [{"type": "game_resumed", "reason": "rollback", "_seq": 15}]}])
    assert c._wait_load_ready("load", .2)["reason"] == "load_superseded"


@pytest.mark.parametrize("retained_slot", [None, "1-first"])
def test_stateless_nonce_retry_cannot_report_success_for_different_slot(monkeypatch, retained_slot):
    c = client()
    c._pending_load = None
    state = frame(ready=True)
    state["restoration"]["slot"] = retained_slot
    reader(monkeypatch, c, [state])
    monkeypatch.setattr(c, "_send_command", lambda *a, **k: pytest.fail("Load re-executed"))
    assert c.command("load", slot="second", _nonce="load")["reason"] == "load_retry_payload_mismatch"

@pytest.mark.parametrize("has_continuation", [False, True])
@pytest.mark.parametrize("restore_id", ["restore", None])
def test_retained_load_invalidation_blocks_retry_before_first_observation(monkeypatch, has_continuation, restore_id):
    c = client()
    if not has_continuation:
        c._pending_load = None
    state = {"instance_id": "bridge", "reset_generation": 3, "restoration": None,
             "restoration_invalidations": [{"command_nonce": "load", "restore_id": restore_id,
                                             "superseded": True, "superseded_by": "reset"}]}
    reader(monkeypatch, c, [state])
    monkeypatch.setattr(c, "_send_command", lambda *a, **k: pytest.fail("Load re-executed"))
    result = c.command("load", _nonce="load", _deadline=_now() + .2)
    assert result["reason"] == "load_superseded"
    assert c._pending_load is None


def test_unaccepted_load_503_redelivers_exact_pinned_body_once(monkeypatch):
    c = client()
    c._pending_load = None
    base = {"instance_id": "bridge", "reset_generation": 2, "command_replay_epoch": 0, "event_counter": 10}
    posts = []
    def get(*a, **k):
        return 200, copy.deepcopy(frame(ready=True) if len(posts) >= 2 else base)
    def post(path, body, **kwargs):
        posts.append(copy.deepcopy(body))
        return (503, {"error": "Not accepted"}) if len(posts) == 1 else (200, {"message": "Accepted"})
    monkeypatch.setattr(c, "_get", get)
    monkeypatch.setattr(c, "_post", post)
    assert c.command("load", slot="first", _fresh_nonce="load", _deadline=_now() + .5)["acceptance_unknown"]
    result = c.command("load", _nonce="load", _deadline=_now() + .5)
    assert result["presentation_ready"]
    assert posts == [{"name": "load", "nonce": "load", "args": {"slot": "first"},
                      "instance_id": "bridge", "reset_generation": 2, "command_replay_epoch": 0}] * 2


@pytest.mark.parametrize("reason", ["stale_game_instance", "stale_generation", "load_superseded"])
def test_pinned_redelivery_rejection_retires_unknown_load(monkeypatch, reason):
    c = client()
    c._pending_load = None
    posts = []
    reader(monkeypatch, c, [{"instance_id": "bridge", "reset_generation": 2, "event_counter": 10}])
    def post(path, body, **kwargs):
        posts.append(copy.deepcopy(body))
        return (503, {"error": "Not accepted"}) if len(posts) == 1 else (409, {"reason": reason, "error": "Timeline changed during admission"})
    monkeypatch.setattr(c, "_post", post)
    c.command("load", slot="first", _fresh_nonce="load", _deadline=_now() + .5)
    # A changed generation in the GET cannot refresh the submitted pins.
    reader(monkeypatch, c, [{"instance_id": "bridge", "reset_generation": 3, "event_counter": 10}])
    result = c.command("load", _nonce="load", _deadline=_now() + .5)
    assert result["reason"] == reason
    assert c._pending_load is None
    assert posts[1] == posts[0]
    assert posts[1]["reset_generation"] == 2


def test_unknown_load_redelivery_is_bounded_per_observation(monkeypatch, clock):  # noqa: F811
    c = client()
    c._pending_load = None
    posts = []
    reader(monkeypatch, c, [{"instance_id": "bridge", "reset_generation": 2, "event_counter": 10}])
    monkeypatch.setattr(c, "_post", lambda *a, **k: (posts.append(a) or 503, {"error": "Offline"}))
    c.command("load", slot="first", _fresh_nonce="load", _deadline=clock.monotonic() + .5)
    result = c.command("load", _nonce="load", _deadline=clock.monotonic() + .05)
    assert result["acceptance_unknown"]
    assert len(posts) == 2
    assert c._pending_load["submission_unknown"]


def test_late_load_failure_receipt_ends_the_pending_load(monkeypatch):
    """A failure shown later by wait ends the load: a new load is sent, not refused."""
    c = client()
    c._command_receipt_watches["load"] = "load"
    failure = {"type": "command_result", "command": "load", "nonce": "load", "success": False,
               "error": "Save 'checkpoint' not found.", "reason": "load_failed", "_seq": 12}
    reader(monkeypatch, c, [{"instance_id": "bridge", "reset_generation": 2, "event_counter": 12,
                             "transcript": [failure]}])
    late = [e for e in c.poll(timeout=0, one_shot=True) if e.get("late_command_result")]
    assert late and late[0]["success"] is False
    assert c._pending_load is None
    sent = []
    monkeypatch.setattr(c, "_send_command", lambda name, args=None, nonce=None, **k: sent.append(
        (name, args)) or (_ for _ in ()).throw(RuntimeError("sent")))
    with pytest.raises(RuntimeError):
        c.command("load", slot="other", _deadline=_now() + .5)
    assert sent == [("load", {"slot": "other"})]


def test_engine_handoff_receipt_keeps_the_pending_load(monkeypatch):
    c = client()
    handoff = {"type": "command_result", "command": "load", "nonce": "load", "success": False,
               "execution_pending": True, "_seq": 12}
    reader(monkeypatch, c, [{"instance_id": "bridge", "reset_generation": 2, "event_counter": 12,
                             "transcript": [handoff]}])
    c.poll(timeout=0, one_shot=True)
    assert c._pending_load is not None


def test_resume_reads_kept_receipt_when_full_read_is_capped(monkeypatch):
    """A capped full read misses the failure; the bridge's receipt store has it."""
    c = client()
    reader(monkeypatch, c, [{"instance_id": "bridge", "reset_generation": 2, "event_counter": 90000,
                             "transcript_truncated": 5000, "transcript_floor": 85000,
                             "transcript": [{"type": "narration", "text": "later story", "_seq": 90000}]}])
    posts = []
    def post(path, body, **kwargs):
        posts.append((path, body))
        return 200, {"command_result": {"type": "command_result", "command": "load", "nonce": "load",
                                        "success": False, "error": "Save 'checkpoint' not found."}}
    monkeypatch.setattr(c, "_post", post)
    result = c.command("load", _nonce="load", _deadline=_now() + .4)
    assert result["error"] == "Save 'checkpoint' not found."
    assert posts == [("/command-result", {"name": "load", "nonce": "load"})]
    assert c._pending_load is None


def test_uncapped_full_read_asks_no_receipt_store(monkeypatch):
    c = client()
    reader(monkeypatch, c, [{"instance_id": "bridge", "reset_generation": 2, "event_counter": 12,
                             "transcript": [{"type": "narration", "text": "x", "_seq": 12}]}])
    monkeypatch.setattr(c, "_post", lambda *a, **k: (_ for _ in ()).throw(AssertionError("posted")))
    assert c._wait_load_ready("load", .2)["reason"] == "load_confirmation_pending"



# A load the game leaves before its first frame (a timed pause the engine
# skips after a load, at the end of the script) applied: the bridge kept its
# applied restoration, superseded by the return to the title.

@pytest.mark.parametrize("receipt", [True, False])
def test_a_load_the_game_leaves_at_once_is_reported_applied(tmp_path, monkeypatch, receipt):
    patch_text_interface(monkeypatch, ["mcp"])
    transport = InMemoryBridgeTransport(tmp_path / "bridge_left_at_once").install(monkeypatch)
    try:
        client_obj, shim_peer, gs = transport.provision_slot("load-left-at-once")
        assert gs is not None
        ctx = handlers.HandlerContext(client_obj)
        shim_peer.push_event({"type": "narration", "text": "Before the load."})
        handlers.handle_tool(ctx, "wait", {"timeout": 1})

        def on_after_dispatch(method, path, status, _body):
            if method == "POST" and path.endswith("/command") and status == 200:
                cmd = gs.consume_command()
                if cmd and cmd.get("name") == "load":
                    nonce = cmd["nonce"]
                    shim_peer.push_event({"type": "game_resumed", "reason": "load", "restore_id": "restore", "command_nonce": nonce})
                    if receipt:
                        shim_peer.push_event({
                            "type": "command_result",
                            "command": "load",
                            "nonce": nonce,
                            "success": True,
                            "slot": "1-end",
                            "restore_id": "restore",
                            "presentation_ready": False,
                        })
                    shim_peer.push_event({"type": "left_to_title"})

        transport.after_dispatch_hooks.append(on_after_dispatch)
        result = handlers.handle_tool(ctx, "load", {"slot": "1-end"})
        text = handlers.render_tool_result_text(result)
        if not receipt:
            assert result.get("outcome_unconfirmed") is True, result
            return
        assert result.get("success") is True and result.get("applied") is True, result
        assert result.get("outcome_unconfirmed") is not True and "unconfirmed" not in text.lower(), text
        assert "[Game loaded" in text and "[Returned to the title.]" in text, text
        assert text.index("[Game loaded") < text.index("[Returned to the title.]"), text
        follow = handlers.render_tool_result_text(handlers.handle_tool(ctx, "wait", {"timeout": 1}))
        assert "[Game loaded" not in follow and "[Returned to the title.]" not in follow, follow
    finally:
        transport.close()


@pytest.mark.parametrize("ready", [True, False])
def test_recovered_superseded_load_says_whether_it_was_shown(monkeypatch, ready):
    """A load superseded after its ready frame was shown, not left before readiness."""
    c = client()
    old = dict(command_nonce="load", restore_id="first", applied=True, ready=ready,
               ready_seq=16 if ready else None, boundary_seq=12, superseded_by="load", superseded=True)
    state = dict(instance_id="bridge", reset_generation=3, event_counter=21,
                 restoration_invalidations=[old],
                 restoration=dict(command_nonce="next", restore_id="second", boundary_seq=20))
    reader(monkeypatch, c, [state])
    result = c.command("load", _nonce="load", _deadline=_now() + 1)
    assert result.get("applied") is True, result
    assert bool(result.get("left_before_ready")) is (not ready), result
    assert bool(result.get("left_after_ready")) is ready, result


# A nonce names one load. A retry naming another slot is refused, whatever
# the bridge retained for that nonce: current, superseded or never dispatched.

def _bridge_reader(monkeypatch, c, game):
    def get(path, params=None, **kwargs):
        assert path == "/state"
        params = params or {}
        return 200, game.get_state(since=int(params.get("since", 0)),
                                   include_transcript=params.get("transcript") != "none")
    monkeypatch.setattr(c, "_get", get)


@pytest.mark.parametrize("applied", [True, False])
@pytest.mark.parametrize("requested", ["1-first", "second"])
def test_superseded_load_outcome_answers_only_its_own_slot(monkeypatch, applied, requested):
    c = client()
    c._pending_load = None
    old = dict(command_nonce="load", restore_id="first", applied=applied, ready=True, ready_seq=16,
               boundary_seq=12, superseded=True, superseded_by="load", slot="1-first", requested_slot="1-first")
    reader(monkeypatch, c, [dict(instance_id="bridge", reset_generation=3, event_counter=21,
                                 restoration_invalidations=[old])])
    monkeypatch.setattr(c, "_send_command", lambda *a, **k: pytest.fail("Load re-executed"))
    result = c.command("load", slot=requested, _nonce="load", _deadline=_now() + .2)
    if requested != "1-first":
        assert result["reason"] == "load_retry_payload_mismatch", result
        assert result["success"] is False and not result.get("applied"), result
        assert result["resume_with"] == {"command_nonce": "load"}
    elif applied:
        assert result["success"] is True and result["slot"] == "1-first", result
    else:
        assert result["reason"] == "load_superseded", result


@pytest.mark.parametrize("requested", ["1-save", "2-other"])
def test_discarded_queued_load_answers_only_its_own_slot(monkeypatch, requested):
    from vnflight.bridge import GameState
    from test_load_readiness_bridge import load_command
    game = GameState()
    assert game.submit_command_with_ack(load_command(game))[0]
    game.push_event({"type": "game_resumed", "reason": "rollback"})  # Discards the queued load.
    c = BridgeClient("http://localhost:1")
    c.instance_id, c._instance_reset_generation = game.instance_id, game.reset_generation
    _bridge_reader(monkeypatch, c, game)
    monkeypatch.setattr(c, "_send_command", lambda *a, **k: pytest.fail("Load re-executed"))
    result = c.command("load", slot=requested, _nonce="load-1", _deadline=_now() + .2)
    assert result["reason"] == ("load_superseded_before_dispatch" if requested == "1-save"
                                else "load_retry_payload_mismatch"), result


# A failed load changes no timeline. Its first, full /state read keeps only
# the newest rows within a byte cap; the rows it leaves out after the
# reader's cursor are still retained, so they stay the reader's story.

def _capped_game(rows):
    from vnflight.bridge import GameState
    game = GameState()
    game._MAX_STATE_TRANSCRIPT_BYTES = 4000
    for i in range(1, rows + 1):
        game.push_event(dict(type="narration", text="Line {}. ".format(i) + "abc" * 100))
    game.push_event(dict(type="command_result", command="load", nonce="missing",
                         success=False, error="No such slot."))
    return game


def _capped_client(game):
    c = BridgeClient("http://localhost:1")
    c.instance_id, c._instance_reset_generation = game.instance_id, game.reset_generation
    c.cursor = 1
    c._pending_load = dict(nonce="missing", instance_id=game.instance_id, start_seq=1,
                           args={"slot": "missing"})
    return c


def test_failed_load_keeps_unread_story_a_capped_full_read_left_out(monkeypatch):
    game = _capped_game(60)
    assert game.get_state()["transcript_truncated"]  # The full read is capped.
    c = _capped_client(game)
    _bridge_reader(monkeypatch, c, game)
    result = c.command("load", _nonce="missing", _deadline=_now() + 2)
    assert result.get("error") == "No such slot.", result
    held = c._prefetched_events
    assert not [row for row in held if row.get("event_gap")], held[:2]
    assert [row["_seq"] for row in held if row.get("type") == "narration"] == list(range(2, 61))
    assert c.cursor == 61


def test_failed_rows_read_after_a_capped_full_read_moves_no_cursor(monkeypatch):
    game = _capped_game(60)
    c = _capped_client(game)
    _bridge_reader(monkeypatch, c, game)
    full = c._get

    def get(path, params=None, **kwargs):
        if (params or {}).get("since"):
            return 0, None  # Every read from the cursor fails.
        return full(path, params=params, **kwargs)
    monkeypatch.setattr(c, "_get", get)
    result = c._wait_load_ready("missing", .3)
    assert result.get("success") is not True, result
    assert c.cursor == 1 and not c._prefetched_events


@pytest.mark.parametrize(
    "event,fetch,lose_ack",
    [
        ({"type": "left_to_title"}, True, False),
        ({"type": "left_to_title"}, False, False),
        ({"type": "game_resumed", "reason": "rollback"}, True, False),
        ({"type": "game_resumed", "reason": "rollback"}, True, True),
        ({"type": "left_to_title"}, True, True),
    ],
)
def test_load_recovery_after_timeline_exit_all_combinations(tmp_path, event, fetch, lose_ack):
    from vnflight.bridge import GameState

    state = GameState(str(tmp_path))
    try:
        state.push_event({"type": "narration", "text": "Original"})
        c = BridgeClient("http://127.0.0.1:1")
        submits = []

        def get(path, params=None, **kw):
            assert path == "/state"
            return 200, state.get_state(since=int((params or {}).get("since", 0)))

        def post(path, body, **kw):
            assert path == "/command"
            submits.append(body["nonce"])
            ok, msg, ack = state.submit_command_with_ack(body)
            if len(submits) == 1:
                assert ok
                if fetch:
                    assert state.consume_command() == body
                state.push_event(event)
                assert not state.pending_commands
                if lose_ack:
                    return 0, {"error": "simulated lost ack"}
            return (200 if ok else 400), dict(ack, message=msg)

        c._get = get
        c._post = post
        ctx = handlers.HandlerContext(c)

        def call(**kw):
            return handlers.handle_tool(ctx, "load", dict(kw, _transport_deadline=_now() + 1))

        result = call(slot="1-owned")
        if lose_ack:
            result = call(command_nonce=submits[0])
        assert result["reason"] == ("load_superseded" if fetch else "load_superseded_before_dispatch")
        assert c._pending_load is None
        assert len(set(submits)) == 1
    finally:
        state._close_log()
        state._durability.close()


def _superseded_load_invalidation(kind):
    base = {
        "command_nonce": "load",
        "restore_id": None if kind == "queued" else "restore",
        "dispatch_started": kind != "queued",
        "applied": kind == "applied",
        "superseded": True,
        "superseded_by": "rollback",
    }
    if kind != "queued":
        base.update(boundary_seq=11, ready=False)
    return base


def _assert_superseded_load_outcome(result, kind):
    from vnflight.action_outcome import action_verdict
    from vnflight.shim_schema import reason_category

    verdict = action_verdict(result)
    if kind == "queued":
        assert reason_category(result["reason"]) == "not_dispatched"
        assert result["delivery"] == "not_sent" and result["execution_applied"] is False
        assert result["retry_safe"] is True and not result.get("mutation_may_have_applied")
        assert (verdict.kind, verdict.exit_code) == ("refused", 1)
    elif kind == "applied":
        assert result["success"] is True and result["applied"] is True and result["confirmed"] is True
        assert result["left_before_ready"] == "rollback" and result["presentation_ready"] is False
        assert not result.get("outcome_unconfirmed") and verdict.exit_code == 0
    else:
        assert result["reason"] == "load_superseded"
        assert result["mutation_may_have_applied"] is True and result["retry_safe"] is False
        assert "delivery" not in result and "execution_applied" not in result
        assert (verdict.kind, verdict.exit_code) == ("unconfirmed", 3)


@pytest.mark.parametrize("kind", ["queued", "begun", "applied", "queued_plus_begun"])
def test_waiter_reports_superseded_load_by_dispatch_and_apply_evidence(monkeypatch, kind):
    c = client()
    if kind == "queued_plus_begun":
        records = [_superseded_load_invalidation("queued"), _superseded_load_invalidation("begun")]
        expected = "begun"
    else:
        records = [_superseded_load_invalidation(kind)]
        expected = kind
    reader(monkeypatch, c, [{"instance_id": "bridge", "reset_generation": 3, "restoration": None, "restoration_invalidations": records}])
    _assert_superseded_load_outcome(c._wait_load_ready("load", 0.2), expected)
    assert c._pending_load is None


@pytest.mark.parametrize("mode", ["erased", "rollback"])
def test_dispatched_not_applied_supersession_is_unconfirmed_via_waiter(monkeypatch, mode):
    c = client()
    if mode == "erased":
        reader(monkeypatch, c, [frame(applied=False)])
        assert not c._wait_load_ready("load", 0.02)["success"]
        reader(monkeypatch, c, [{"instance_id": "bridge", "reset_generation": 3, "restoration": None}])
    else:
        c._pending_load = {"nonce": "load", "instance_id": "bridge", "start_seq": 10}
        reader(
            monkeypatch,
            c,
            [
                {
                    "instance_id": "bridge",
                    "reset_generation": 3,
                    "restoration": None,
                    "transcript": [{"type": "game_resumed", "reason": "rollback", "_seq": 15}],
                }
            ],
        )
    _assert_superseded_load_outcome(c._wait_load_ready("load", 0.2), "begun")


def test_bridge_dispatched_load_leaves_no_not_dispatched_record():
    from vnflight.bridge import GameState

    state = GameState()
    cmd = {
        "name": "load",
        "nonce": "load",
        "instance_id": state.instance_id,
        "reset_generation": state.reset_generation,
        "args": {"slot": "1-1"},
    }
    assert state.submit_command_with_ack(cmd)[0]
    assert state.consume_command()["nonce"] == "load"
    state.push_event({"type": "game_resumed", "reason": "rollback"})
    assert not any(
        r.get("command_nonce") == "load" and r.get("dispatch_started") is False
        for r in state.get_state()["restoration_invalidations"]
    )


def test_bridge_ack_for_begun_superseded_load_is_unconfirmed():
    from vnflight.bridge import GameState

    state = GameState()
    cmd = {
        "name": "load",
        "nonce": "load-1",
        "instance_id": state.instance_id,
        "reset_generation": state.reset_generation,
        "args": {"slot": "1-1"},
    }
    assert state.submit_command_with_ack(cmd)[0]
    assert state.consume_command()["nonce"] == "load-1"
    state.push_event({"type": "game_resumed", "reason": "load", "restore_id": "restore", "command_nonce": "load-1"})
    state.push_event({"type": "game_resumed", "reason": "load", "restore_id": "native-load", "command_nonce": None})
    success, message, ack = state.submit_command_with_ack(cmd)
    assert not success
    _assert_superseded_load_outcome(dict(ack, ok=False, success=False, error=message), "begun")


def test_fresh_save_preflight_refusal_keeps_not_sent_evidence():
    from vnflight.action_outcome import action_verdict, transport_timeout_before_submission

    result = client_mod._save_preflight_refusal(transport_timeout_before_submission(), None)
    assert result["delivery"] == "not_sent" and result["execution_applied"] is False
    assert action_verdict(result).kind == "refused"
