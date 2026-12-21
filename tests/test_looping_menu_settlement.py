"""A rendered new menu occurrence can repeat labels without being a stale menu."""
import threading
import time

import pytest

from credential_helpers import provision
from test_session_runtime import running_bridge
from vnflight import handlers
from vnflight.bridge import GameState
from vnflight.jsonl_store import JsonlStore


LABELS = ["Ask about the road", "Ask about the weather", "Leave"]


class MenuStream:
    def __init__(self, game, source="owned-shim"):
        self.game, self.source, self.sequence, self.menu_id = game, source, 0, 0

    def event(self, kind, **fields):
        self.sequence += 1
        row = dict(type=kind, _source_id=self.source, _shim_instance=self.source,
                   _source_lane="story", _source_seq=self.sequence, timeline_serial=1)
        row.update(fields)
        self.game.push_event(row)
        return row

    def request(self):
        self.menu_id += 1
        self.game.set_pending_request(dict(type="choice_request",
            id="menu-" + str(self.menu_id), choices=LABELS, timeline_serial=1))

    def frame(self, **change):
        return self.event("game_state", **dict(dict(
            interactions=[dict(id="choice-" + str(i), source="choice", type="choice",
                index=i, display_label=label, screen="choice") for i, label in enumerate(LABELS, 1)],
            choices=LABELS, choice_request_id="menu-" + str(self.menu_id),
            screen_buttons=[], interaction_owner="owned-context"), **change))

    def clicked(self, command):
        fields = dict(command="act", nonce=command["nonce"], success=True,
            resolved_as="choice", interaction_type="choice",
            label=LABELS[1], index=2, request_id="menu-" + str(self.menu_id))
        self.event("command_result", execution_pending=True, **fields)
        return self.event("command_result", execution_pending=False, **fields)


def test_same_labels_new_occurrence_finishes_public_act_promptly(running_bridge, monkeypatch):
    # Measure how quickly the reader recognizes the new occurrence. Keep
    # the journal visible, without timing the disk's crash-durability sync.
    monkeypatch.setattr(JsonlStore, "sync", staticmethod(lambda stream: stream.flush()))
    client = provision(running_bridge, "owned-loop-menu")
    game = running_bridge.slots.get(client.credential.binding.slot_id)
    stream = MenuStream(game, client.fixture_shim_instance)
    stream.request()
    stream.frame()
    stop, errors, commands = threading.Event(), [], []
    def engine():
        try:
            while not stop.wait(0.01):
                command = game.consume_command()
                if command is None:
                    continue
                commands.append(command)
                # Submit on the same writer as the HTTP reader. Direct
                # journal writes can collide with its in-flight snapshots.
                with game._durability.batch():
                    stream.clicked(command)
                    stream.event("choice_resolved", request_id="menu-" + str(stream.menu_id))
                with game._durability.batch():
                    stream.request()
                    stream.frame()
                game._durability.barrier(timeout=3)
        except Exception as error:
            errors.append(error)
    worker = threading.Thread(target=engine, daemon=True)
    worker.start()
    try:
        ctx = handlers.HandlerContext(client)
        handlers.handle_state(ctx, {"brief": False})
        started = time.monotonic()
        result = handlers.handle_act(ctx, {"target": "2", "timeout": 8})
        elapsed = time.monotonic() - started
        assert not errors
        assert len(commands) == 1
        assert result["transaction_state"] == "settled", result
        assert elapsed < 4, (elapsed, result)
        assert "Selected 2: Ask about the weather" in handlers.render_tool_result_text(result)
        assert handlers._pending_request_id(result) == "menu-2"
    finally:
        stop.set()
        worker.join(3)
        assert not worker.is_alive()


@pytest.mark.parametrize("fault", [None, "no_frame", "old_request", "old_position",
                                  "wrong_source", "wrong_timeline"])
def test_successor_proof_needs_the_new_owned_post_execution_frame(fault):
    game = GameState()
    game._shim_transport.claim("owned-shim")
    stream = MenuStream(game)
    stream.request()
    stream.frame()
    ok, error, _ = game.submit_command_with_ack(dict(name="act", nonce="one",
        reset_generation=game.reset_generation, args=dict(index=2, request_id="menu-1")))
    assert ok, error
    command = game.consume_command()
    receipt = stream.clicked(command)
    stream.request()
    record = game._act_transactions["one"]
    assert record.get("settled_by") != "choice_request_successor"
    changes = {}
    if fault == "old_request":
        changes["choice_request_id"] = "menu-1"
    elif fault == "old_position":
        changes["_source_seq"] = receipt["_source_seq"]
    elif fault == "wrong_source":
        changes["_source_id"] = "retired-shim"
    elif fault == "wrong_timeline":
        changes["timeline_serial"] = 0
    if fault != "no_frame":
        stream.frame(**changes)
    assert (record.get("settled_by") == "choice_request_successor") is (fault is None)


@pytest.mark.parametrize("state", ["accepted", "failed", "rejected"])
def test_unexecuted_choices_never_get_a_selected_receipt(state):
    result = dict(transaction=dict(transaction_state=state, resolved_as="choice",
                                   index=2, label=LABELS[1]))
    assert "Selected " not in handlers.render_tool_result_text(result)
