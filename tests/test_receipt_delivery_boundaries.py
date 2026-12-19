"""Retries and stream resets against the real bridge state machine."""
import pytest

from vnflight import handlers
from vnflight.bridge import GameState
from vnflight.client import BridgeClient, input_continuation_metadata


@pytest.fixture
def peer(tmp_path):
    g = GameState(storage_dir=str(tmp_path))
    g.configure_identity(1, "probe")
    c = BridgeClient()

    def get(path, params=None, **kw):
        p = params or {}
        if path == "/state":
            return 200, g.get_state(since=int(p.get("since", 0)))
        if path == "/transaction":
            if "ack" in p:
                ack = g.acknowledge_action_events(p["action_nonce"], int(p["ack"]))
                return (200 if ack == "ok" else 500), {}
            return 200, {"transaction": g.get_action_transaction(p["action_nonce"])}
        if path == "/input-result":
            return 200, g.get_input_result(p["request_id"], p.get("attempt_id"))
        if path == "/screen":
            return 200, g.get_screen_response()
        if path == "/pending":
            return 200, {"pending": g.get_pending_request()}
        if path == "/status":
            return 200, {"status": "running"}
        if path == "/game_state":
            return 200, {"game_state": g.get_game_state()}
        raise AssertionError(path)

    c._get = get
    g.push_event(dict(type="context", context="in_game"))
    try:
        yield g, c
    finally:
        g._durability.close()


@pytest.mark.parametrize("nonce", ["valid", "", "  "])
def test_repeated_act_on_reusable_control(peer, nonce):
    import time
    g, c = peer
    g._ACTION_ATTRIBUTED_OUTCOME_SETTLE_GRACE = .05
    g.push_event(dict(type="game_state", interactions=[dict(id="go", type="other",
        source="button", index=1, screen="hub", display_label="Go", label="Go")]))
    g.push_event(dict(type="screen_content", screens=["hub"], buttons=[dict(label="Go", screen="hub")]))
    delivered = []

    def post(path, body, **kw):
        assert path == "/command"
        ok, msg, ack = g.submit_command_with_ack(body)
        cmd = g.consume_command() if ok else None
        if cmd:
            delivered.append(cmd["nonce"])
            g.push_event(dict(type="command_result", command="act", success=True,
                              nonce=cmd["nonce"], resolved_as="button"))
            g.push_event(dict(type="notification", text="Counter +1"))
            time.sleep(.65)
        return (200 if ok else 409), dict(ack, message=msg)

    c._post = post
    ctx = handlers.HandlerContext(c)
    c.poll()
    for _ in range(2):
        result = handlers.handle_tool(ctx, "act", dict(target="Go", action_nonce=nonce, wait=True, timeout=1.5))
    assert delivered == (["valid"] if nonce == "valid" else [])
    if not delivered:
        assert result["reason"] == "invalid_arguments"


@pytest.mark.parametrize("name", ["act", "adjust", "drag"])
@pytest.mark.parametrize("nonce", [None, "", "  ", 42])
def test_invalid_action_nonce_is_rejected_before_targeting(peer, name, nonce):
    g, c = peer
    args = dict(target="Go", action_nonce=nonce)
    if name == "adjust":
        args["value"] = .5
    if name == "drag":
        args["source"] = "Source"
    result = handlers.handle_tool(handlers.HandlerContext(c), name, args)
    assert result["reason"] == "invalid_arguments" and "action_nonce" in result["error"]
    assert g.consume_command() is None


@pytest.mark.parametrize("late", [True, False])
def test_restored_input_without_text_cannot_identify_a_new_submission(peer, late):
    g, c = peer
    g.set_pending_request(dict(type="input_request", id="pin", masked=True, prompt="PIN?"))
    inflight, delivered = [], []

    def timeout(path, data, **kw):
        inflight.append(dict(data))
        return 0, {"reason": "request_timeout"}

    c._post = timeout
    c.input_text("old", wait=False)
    retry = BridgeClient()
    retry._pending_input = input_continuation_metadata(c._pending_input)
    assert "text" not in retry._pending_input["body"]

    def post(path, data, **kw):
        if late:
            assert g.submit_action(inflight[0])[0]
        ok, msg = g.submit_action(data)
        action = g.consume_action("pin")
        delivered.append(action["text"])
        g.push_event(dict(type="input_resolved", request_id="pin", input_nonce=action["input_nonce"],
                          success=True, resolved_by="external", masked=True))
        return (200 if ok else 409), dict(accepted=ok, message=msg)

    retry._get, retry._post = c._get, post
    result = retry.input_text("new", request_id="pin", timeout=.6)
    assert delivered == (["old"] if late else ["new"])
    assert result["confirmed"] is (not late), result


def test_restart_keeps_unread_story_but_not_scoped_copies(peer):
    g, c = peer
    g.push_event(dict(type="narration", text="Before."))
    c.poll()
    cmd = dict(name="act", nonce="n1", reset_generation=g.reset_generation, args={"index": 1})
    assert g.submit_command_with_ack(cmd)[0] and g.consume_command()
    g.push_event(dict(type="command_result", command="act", success=True, nonce="n1"))
    g.push_event(dict(type="narration", text="Last words."))
    assert any(e.get("text") == "Last words." for e in c.wait(timeout=.1, action_nonce="n1").events)
    g.push_event(dict(type="narration", text="Unread."))
    g.reset(source=dict(_shim_instance="old", carry_story=True))
    assert [e["text"] for e in c.poll() if e["type"] == "narration"] == ["Unread."]


@pytest.mark.parametrize("failed", [True, False])
def test_late_load_recovery_skips_story_before_the_newest_load(peer, failed):
    g, c = peer
    g.push_event(dict(type="narration", text="Before."))
    c.poll()
    cmd = dict(name="load", nonce="n1", instance_id=g.instance_id,
               reset_generation=g.reset_generation, args={"slot": "1-owned"})
    assert g.submit_command_with_ack(cmd)[0] and g.consume_command()
    if failed:
        c._pending_load = dict(nonce="n1", instance_id=g.instance_id, start_seq=2,
                               start_generation=g.reset_generation, args=cmd["args"])
    else:
        g.push_event(dict(type="command_result", command="load", success=True, nonce="n1",
                          restore_id="first", slot="1-owned"))
        g.push_event(dict(type="game_resumed", reason="load", command_nonce="n1", restore_id="first"))
        g.push_event(dict(type="load_ready", command_nonce="n1", restore_id="first",
                          pending_request=None, screen_content={}, game_state={}))
    g.push_event(dict(type="narration", text="Abandoned between saves."))
    if failed:
        g.push_event(dict(type="command_result", command="load", success=False, nonce="n1",
                          command_retired=True, mutation_may_have_applied=True,
                          execution_pending=False, reason="load_failed_label", retry_safe=False))
    g.push_event(dict(type="game_resumed", reason="load", restore_id="second"))
    g.push_event(dict(type="load_ready", restore_id="second", pending_request=None,
                      screen_content={}, game_state={}))
    g.push_event(dict(type="narration", text="Current line."))
    c._post = lambda *a, **kw: (409, {})
    result = handlers.handle_load(handlers.HandlerContext(c), dict(command_nonce="n1"))
    rows = c.poll()
    assert "Abandoned between saves." not in str((rows, result))
    text = handlers.render_tool_result_text(result) + "\n".join(e.get("text", "") for e in rows)
    assert text.count("Current line.") == 1, (rows, result)
    assert text.count("1 unread line(s)") == 1, (rows, result)


def test_refused_first_attempt_is_distinct_from_an_unsent_retry(peer):
    g, client = peer
    g.push_event(dict(type="game_state", interactions=[dict(id="go", type="other",
        source="button", index=1, screen="hub", display_label="Go", label="Go")]))
    g.push_event(dict(type="screen_content", screens=["hub"], buttons=[dict(label="Go", screen="hub")]))
    client.poll()
    posts = iter([(429, {"error": "busy"}), (0, dict(reason="request_timeout", request_not_sent=True))])
    client._post_continuation = lambda *a, **k: next(posts)
    outcome = client.act("Go")
    assert outcome["submission_attempted"] and outcome["not_applied"], outcome
    assert "busy" in outcome["error"] and "retry was not sent" in outcome["error"]


@pytest.mark.parametrize("status", [401, 403, 422])
def test_definitive_act_refusal_never_reposts(peer, status):
    g, client = peer
    g.push_event(dict(type="game_state", interactions=[dict(id="go", type="other",
        source="button", index=1, screen="hub", display_label="Go", label="Go")]))
    g.push_event(dict(type="screen_content", screens=["hub"], buttons=[dict(label="Go", screen="hub")]))
    client.poll()
    posts = iter([(status, {"error": "Not accepted."})])
    client._post_continuation = lambda *a, **k: next(posts)
    outcome = client.act("Go")
    assert outcome["error"] == "Not accepted."


def test_alternating_counters_do_not_count_as_growing_panels():
    window = handlers._StoryWindow(0, 240, 20)
    def tick(name, n, rows):
        last = name + " " + str(n)
        return window.new_story(dict(type="screen_text", overlay_screens=[name],
            passive_overlay_delta=[last], overlay_texts=["header"] * rows + [last]))
    assert tick("health", 3, 0)
    assert tick("countdown", 10, 2)
    assert not tick("health", 4, 0)
    assert not tick("countdown", 9, 2)


def test_long_screen_read_does_not_stop_tracking_new_lines():
    window = handlers._StoryWindow(0, 240, 20)
    for n in range(1050):
        assert window.new_story(dict(type="screen_text", text="Chapter " + chr(0x4e00 + n)))
    assert not window.new_story(dict(type="screen_text", text="Chapter " + chr(0x4e00 + n)))
    assert len(window._screen_lines) == 1024


def test_scan_refuses_network_and_device_paths_before_io(monkeypatch):
    from pathlib import Path
    from vnflight.save_scan import bounded_save_scan
    def forbidden(*args):
        raise AssertionError("unexpected path access")
    monkeypatch.setattr(Path, "exists", forbidden)
    for path in (r"\\example\share", "//example/share", r"\\?\C:\saves", r"\\.\C:\saves"):
        assert handlers.handle_save_scan(None, {"path": path})["reason"] == "invalid_arguments"
    assert bounded_save_scan(Path(r"\\example\share"))["error"] == "invalid_arguments"
