"""Boundaries between a live observation and its persisted or displayed form."""
from types import SimpleNamespace as NS

import pytest

from vnflight import cli, handlers, visual_history
from vnflight.adapter_provenance import source_note
from vnflight.bridge import GameState
from vnflight.client import BridgeClient
from vnflight.drag_history import DragHistory
from vnflight.durability import DurabilityTicket, Busy
from vnflight.render_text import render_speaker
from vnflight.tool_text import _fraction
from vnflight.visual_settings import byte_limit


def test_replayed_automatic_menu_does_not_disarm_story_idle(monkeypatch):
    clock = [0.]
    monkeypatch.setattr(handlers, "time", NS(monotonic=lambda: clock[0]))
    reader = handlers._WaitStoryHandback(None, seconds=237, armed=True, since=0, idle_seconds=20)
    clock[0] = 1
    reader([dict(type="choice_request", id="only"), dict(type="choice_resolved", request_id="only"),
            dict(type="narration", text="New passage.")])
    clock[0] = 22
    assert reader([]) and reader.fired


@pytest.mark.parametrize("source", [0, 50])
def test_command_receipt_ownership_survives_restart(source):
    def read(client, position=source):
        def get(path, **kw):
            assert path == "/transaction"
            event = dict(type="command_result", command="act", action_id=2, nonce="n",
                         success=True, navigation_entered=True)
            if position is not None:
                event["_source_seq"] = position
            return 200, dict(transaction=dict(action_id=2, action_nonce="n", transaction_state="settled",
                                               reset_generation=1, delivery_end=51, events=[event]))
        client._get = get
        return client._wait_action_transaction("n", timeout=1, on_events=bool).events
    stored = {}
    state = NS(set_delivered_action_events=stored.__setitem__, get_delivered_action_events=stored.__getitem__)
    first = BridgeClient()
    assert read(first)
    cli._persist_delivered_ledger(first, state, "slot")
    resumed = BridgeClient()
    cli._restore_delivered_ledger(resumed, state, "slot")
    assert not read(resumed)
    # A later correction is distinct even when the first source index was zero.
    assert read(resumed, source + 1)
    assert not read(resumed, source + 1)
    # Without a position, a receipt cannot claim another correction.
    assert read(resumed, None)
    assert read(resumed, None)
    assert (2, 0) not in resumed._delivered_action_events


@pytest.mark.parametrize("lost", [True, False])
def test_presend_checkpoint_retracted_only_if_definitely_not_sent(tmp_path, lost):
    c = BridgeClient()
    game = GameState(storage_dir=str(tmp_path))
    game.configure_identity(1, "probe")
    game.push_event(dict(type="context", context="in_game"))
    game.push_event(dict(type="game_state", interactions=[dict(id="go", type="other",
        source="button", index=1, screen="hub", display_label="Go", label="Go")]))
    game.push_event(dict(type="screen_content", screens=["hub"], buttons=[dict(label="Go", screen="hub")]))
    saved, requests = [], []
    c._continuation_writer = lambda: saved.append(list(c._uncertain_act_commands))

    def get(path, params=None, **kw):
        assert path == "/state"
        return 200, game.get_state(since=int((params or {}).get("since", 0)))

    def post(path, body, **kw):
        requests.append(body["nonce"])
        if lost and len(requests) == 1:
            assert game.submit_command_with_ack(body)[0]
            return 0, {}
        return 0, dict(request_not_sent=True, reason="request_timeout")

    c._get, c._post = get, post
    try:
        c.poll()
        c.act("Go")
        assert requests and saved[0] == requests[:1]
        assert saved[-1] == (requests[:1] if lost else [])
        if lost:
            assert game.consume_command()["nonce"] == requests[0]
    finally:
        game._durability.close()


def test_start_receipt_in_last_lookup_survives_its_own_reset(monkeypatch):
    from vnflight import client
    c = BridgeClient()
    c._observe_instance(dict(instance_id="same", reset_generation=0))
    clock = [0.]
    monkeypatch.setattr(client, "time", NS(monotonic=lambda: clock[0], sleep=lambda t: clock.__setitem__(0, clock[0]+t)))
    def poll(**kw):
        clock[0] += 3
        return []
    receipt = dict(type="command_result", command="start", nonce="fresh", success=True)
    c.poll = poll
    c._get = lambda *a, **k: (200, dict(instance_id="same", reset_generation=1, transcript=[receipt]))
    assert c._wait_command_result("start", timeout=6, match=lambda row: row.get("nonce") == "fresh") == receipt
    assert c._instance_reset_generation == 1


def test_restored_frames_fence_older_samples():
    gs = GameState()
    def event(kind, seq, **data):
        gs.push_event(dict(type=kind, _source_id="shim", _source_seq=seq, **data))
    event("game_resumed", 5, reason="load", restore_id="r")
    event("load_ready", 6, restore_id="r", pending_request=None,
          screen_content=dict(texts=["New"]), game_state=dict(interactions=[]))
    event("context", 1, context="main_menu")
    event("screen_content", 2, texts=["Old"])
    event("game_state", 3, interactions=[dict(id="old", type="choice", index=1)])
    assert gs.current_context["context"] == "in_game"
    assert gs.current_screen["texts"] == ["New"]
    assert not gs.current_game_state["interactions"]


def test_read_only_drag_receipts_and_predecessor(tmp_path):
    import sqlite3
    path = tmp_path / "drag #1.sqlite"
    history = DragHistory(path)
    assert history.get("x") is None and not path.exists()
    history.claim("x", dict(args={"id": 1}))
    assert history.get("x")["args"] == {"id": 1}
    with history._database() as db, pytest.raises(sqlite3.OperationalError):
        db.execute("CREATE TABLE probe (x TEXT)")
    ticket = DurabilityTicket()
    ticket.done.set()
    ticket.predecessor = DurabilityTicket()
    with pytest.raises(Busy):
        ticket.wait(0)
    ticket.predecessor.done.set()
    ticket.wait(0)


def test_marker_boundaries_and_extreme_settings(monkeypatch):
    monkeypatch.setenv("VNFLIGHT_GAME_TEXT_GUARD", "1")
    assert render_speaker("Username") == "Username"
    assert render_speaker("user").startswith("| ")
    assert _fraction("150%") == 1 and _fraction("0.5%") == .005
    assert _fraction(10**600) == 1
    monkeypatch.setenv("LIMIT", "9" * 800)
    with pytest.raises(ValueError):
        byte_limit("LIMIT", 16)
    with pytest.raises(ValueError):
        source_note("https://:@example.org/mod", "a" * 64)


def test_deferred_image_does_not_leave_its_generated_label():
    frames = [dict(seq=i, capture_sequence=i, image={"data": "image"}) for i in [1, 2]]
    pieces = visual_history.visual_content_items(dict(visual_frames=frames), debug=True)
    parts = []
    for kind, value in pieces:
        if kind == "text":
            parts.append(NS(type=kind, text=value, meta={"vnflight/motion-caption": getattr(value, "sequence", None)}))
        else:
            parts.append(NS(type=kind, data="image", mimeType="image/png",
                            meta={"vnflight/visual-sequence": 1 + sum(p.type == "image" for p in parts)}))
    result = visual_history._bound_image_reply(parts, 1)
    text = " ".join(p.text for p in result if p.type == "text")
    assert "Captured frame 1" in text and "Captured frame 2" not in text


def test_unpositioned_receipt_does_not_extend_one_drain_on_every_poll(monkeypatch):
    from vnflight import client

    clock = [0.]
    monkeypatch.setattr(client, "time", NS(monotonic=lambda: clock[0],
                                           sleep=lambda t: clock.__setitem__(0, clock[0] + t)))
    reader = BridgeClient()
    receipt = dict(type="command_result", command="act", action_id=2, nonce="n", success=True)

    def get(path, **kw):
        if "ack" in kw["params"]:
            return 200, {}
        rows = [receipt]
        if clock[0] >= .2:
            rows.append(dict(receipt, success=False))
        return 200, dict(transaction=dict(action_id=2, action_nonce="n", transaction_state="settled",
                                           delivery_cursor=0, delivery_end=len(rows), events=rows))

    reader._get = get
    result = reader._wait_action_transaction("n", timeout=3, min_wait=.5)
    assert [row["success"] for row in result.events] == [True, False]
    assert clock[0] < 3
    assert not reader._delivered_action_events
