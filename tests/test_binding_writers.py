"""The decision binding moves only with a reply that shows a decision.

The client's binding (last request id, choices and actionable snapshot) is
what the CLI saves as the decision the reader was last shown. Internal reads
(pre-reads, result waits, recovery reads, bookkeeping) observe the game but
never write it; the reply a public call returns publishes it together with
its numbered table.
"""
import copy
import time

from scripted_game import Game
from test_session_runtime import running_bridge  # noqa: F401
from vnflight import handlers
from vnflight.presented_table import table_record

PLAIN = dict(auto_advance_requested=False, mode=None, native_afm_enabled=False,
             line_awaits_click=True, pause_reason=None)


def _call(game, name, **params):
    deadline = time.monotonic() + 15
    return handlers.handle_tool(game.ctx, name, dict(
        params, format="text", _transport_deadline=deadline, _response_deadline=deadline))


def _binding(client):
    return copy.deepcopy((client.last_request_id, client.last_choices, client.last_actionable_snapshot))


def _opening(game):
    game.ev("dialogue", character="Guide", text="Opening line.", mode="adv")
    game.frame(status=PLAIN, new=True)
    _call(game, "wait", timeout=2, _public_wait=True)


def test_client_reads_never_write_the_binding(running_bridge, monkeypatch):  # noqa: F811
    """state, poll and pending reads observe a menu; none of them makes it
    the decision the reader was shown."""
    game = Game(running_bridge, "reads", monkeypatch)
    try:
        _opening(game)
        before = _binding(game.client)
        game.menu("menu-unseen", ["Unseen A", "Unseen B"], status=PLAIN)
        game.state._durability.barrier(timeout=3)
        client = game.client
        assert (client.state().get("pending_request") or {}).get("id") == "menu-unseen"
        client.poll(timeout=0)
        assert (client.pending() or {}).get("id") == "menu-unseen"
        assert client._poll_pending(retries=1) is not None
        assert _binding(client) == before
        # The read caches that compose replies still follow the reads.
        assert client.observed_actionable_snapshot is not None
    finally:
        game.close()


def test_advance_refused_by_an_unread_menu_records_nothing_as_shown(running_bridge, monkeypatch):  # noqa: F811
    """advance's recovery read finds a menu whose lead-up is unread: the reply
    says to read the story first and shows no menu, so neither the binding
    nor the table names it."""
    game = Game(running_bridge, "advance", monkeypatch)
    try:
        def advance(peer, command):
            peer.ev("command_result", command="advance", nonce=command["nonce"], success=False,
                    reason="choice_active", error="A choice is active; use act().")
        game.script["advance"] = advance
        _opening(game)
        before = _binding(game.client)
        game.ev("dialogue", character="Guide", text="Unseen lead-up line.", mode="adv")
        game.menu("menu-unseen", ["Unseen A", "Unseen B"], status=PLAIN)
        game.state._durability.barrier(timeout=3)
        reply = _call(game, "advance")
        assert "menu-unseen" not in str({k: v for k, v in reply.items() if not k.startswith("_")})
        assert _binding(game.client) == before
        assert (table_record(game.client) or {}).get("request_id") != "menu-unseen"
    finally:
        game.close()


def test_a_shown_menu_binds_the_reply_and_its_table_alike(running_bridge, monkeypatch):  # noqa: F811
    """The reply that shows the menu writes the binding, from the same
    decision as its numbered table, and act by number answers it."""
    game = Game(running_bridge, "shown", monkeypatch)
    try:
        def act(peer, command):
            peer.ack_choice(command, "Shown B")
        game.script["act"] = act
        _opening(game)
        game.menu("menu-shown", ["Shown A", "Shown B"], status=PLAIN)
        game.state._durability.barrier(timeout=3)
        reply = _call(game, "wait", timeout=2, _public_wait=True)
        assert "Shown B" in str(reply.get("text") or reply)
        table = table_record(game.client)
        assert game.client.last_request_id == table["request_id"] == "menu-shown"
        assert game.client.last_choices == table["choices"]
        assert game.client.last_actionable_snapshot == table["snapshot"]
        acted = _call(game, "act", target="2", wait=False)
        assert acted.get("action_outcome") != "refused", acted
        assert acted.get("initial_request_id") == "menu-shown", acted
        deadline = time.monotonic() + 3
        while not game.log and time.monotonic() < deadline:
            time.sleep(0.02)
        assert [c.get("name") for c in game.log] == ["act"]
    finally:
        game.close()
