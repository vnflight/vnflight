"""Load application and coherent frame readiness are separate boundaries."""
from argparse import Namespace
import copy
import time

import pytest
from vnflight.client import BridgeClient
from vnflight import cli, handlers
from vnflight.lib import ClientState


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
    assert c.command("load", slot="checkpoint", _nonce="load", _deadline=time.monotonic() + .2)["presentation_ready"]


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
    result = d.command("load", _nonce="load", _deadline=time.monotonic() + .2)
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
    assert restored.command("load", _nonce="load", _deadline=time.monotonic() + .2)["success"]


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
        result = c.command('load', _nonce='load', _deadline=time.monotonic() + .02)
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
    result = handlers.handle_load(ctx, {"slot": "checkpoint", "command_nonce": "load", "_transport_deadline": time.monotonic() + 1})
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
    loaded = handlers.handle_load(ctx, {"slot": "checkpoint", "command_nonce": "load", "_transport_deadline": time.monotonic() + 1})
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
    result = c.command("load", slot="checkpoint", _nonce="load", _deadline=time.monotonic() + .2)
    assert result["reason"] == "load_in_progress"
    assert c._pending_load is not None
    assert c.command("load", _nonce="load", _deadline=time.monotonic() + .2)["success"]


def test_load_post_503_retains_observation_and_never_reexecutes(monkeypatch):
    c = client()
    c._pending_load = None
    reader(monkeypatch, c, [{"instance_id": "bridge", "reset_generation": 2, "event_counter": 10}])
    posts = []
    def post(*args, **kwargs):
        posts.append(args)
        return 503, {"error": "Response lost after enqueue"}
    monkeypatch.setattr(c, "_post", post)
    first = c.command("load", slot="first", _fresh_nonce="load", _deadline=time.monotonic() + .5)
    assert first["acceptance_unknown"]
    assert c._pending_load["nonce"] == "load"
    reader(monkeypatch, c, [frame(ready=True)])
    assert c.command("load", _nonce="load", _deadline=time.monotonic() + .5)["success"]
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
    result = c.command("load", _nonce="load", _deadline=time.monotonic() + .2)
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
    assert c.command("load", slot="first", _fresh_nonce="load", _deadline=time.monotonic() + .5)["acceptance_unknown"]
    result = c.command("load", _nonce="load", _deadline=time.monotonic() + .5)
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
    c.command("load", slot="first", _fresh_nonce="load", _deadline=time.monotonic() + .5)
    # A changed generation in the GET cannot refresh the submitted pins.
    reader(monkeypatch, c, [{"instance_id": "bridge", "reset_generation": 3, "event_counter": 10}])
    result = c.command("load", _nonce="load", _deadline=time.monotonic() + .5)
    assert result["reason"] == reason
    assert c._pending_load is None
    assert posts[1] == posts[0]
    assert posts[1]["reset_generation"] == 2


def test_unknown_load_redelivery_is_bounded_per_observation(monkeypatch):
    c = client()
    c._pending_load = None
    posts = []
    reader(monkeypatch, c, [{"instance_id": "bridge", "reset_generation": 2, "event_counter": 10}])
    monkeypatch.setattr(c, "_post", lambda *a, **k: (posts.append(a) or 503, {"error": "Offline"}))
    c.command("load", slot="first", _fresh_nonce="load", _deadline=time.monotonic() + .5)
    result = c.command("load", _nonce="load", _deadline=time.monotonic() + .05)
    assert result["acceptance_unknown"]
    assert len(posts) == 2
    assert c._pending_load["submission_unknown"]
