"""A rewind's reply reads its own landing, also when the landing frame comes late."""
from format_helpers import patch_text_interface
import threading
import time

import pytest

from scripted_game import Game
from test_session_runtime import running_bridge  # noqa: F401
from vnflight import handlers

HELD = dict(auto_advance_requested=True, mode="afm", native_afm_enabled=False,
            line_awaits_click=True, pause_reason="held_for_advance")


def rewinding_game(server, monkeypatch, *, landing_delay, returned_from=3):
    game = Game(server, "rewinds", monkeypatch)
    game.hold = 0

    def rewind(peer, command):
        peer.hold += 1
        line = "Landing line %d." % peer.hold
        # The receipt comes first; the earlier landing's held frame is still
        # the published one until the rollback row arrives.
        peer.ev("command_result", command="rewind", nonce=command["nonce"], success=True, error=None,
                causal_boundary=True)
        time.sleep(landing_delay)
        # As the shim does: the notice and the held frame name the command.
        peer.ev("game_resumed", reason="rollback", landed_after=dict(who=None, what=line),
                rewind_nonce=command["nonce"])
        peer.ev("dialogue", character="Harper", text=line, mode="adv")
        status = dict(HELD, rewind_hold=peer.hold, rewind_nonce=command["nonce"])
        if peer.hold >= returned_from:
            status["rewind_returned"] = True
        peer.frame(status=status, new=True)

    game.script["rewind"] = rewind
    # A rewind already holds the game: its frame is the published one.
    game.frame(status=dict(HELD, rewind_hold=0))
    return game


def virtual_rewinding_game(server, monkeypatch, *, landing_delay, returned_from=3):
    from scripted_game import VirtualGame, install_virtual_host_clock

    clock = install_virtual_host_clock(monkeypatch, server=server)
    monkeypatch.setitem(globals(), "time", clock)
    game = VirtualGame(server, "rewinds", monkeypatch, clock)
    game.hold = 0

    def rewind(peer, command):
        peer.hold += 1
        line = "Landing line %d." % peer.hold
        peer.ev("command_result", command="rewind", nonce=command["nonce"], success=True, error=None,
                causal_boundary=True)

        def finish():
            peer.ev("game_resumed", reason="rollback", landed_after=dict(who=None, what=line),
                    rewind_nonce=command["nonce"])
            peer.ev("dialogue", character="Harper", text=line, mode="adv")
            status = dict(HELD, rewind_hold=peer.hold, rewind_nonce=command["nonce"])
            if peer.hold >= returned_from:
                status["rewind_returned"] = True
            peer.frame(status=status, new=True)

        if landing_delay > 0:
            peer.after(landing_delay, finish)
        else:
            finish()

    game.script["rewind"] = rewind
    game.frame(status=dict(HELD, rewind_hold=0))
    return game


def test_each_rewind_reply_names_its_own_landing_and_hold(running_bridge, monkeypatch):  # noqa: F811
    game = virtual_rewinding_game(running_bridge, monkeypatch, landing_delay=0.3)
    try:
        replies = []
        for _ in range(3):
            now = time.monotonic()
            result = handlers.handle_tool(game.ctx, "rewind", {
                "format": "text", "_transport_deadline": now + 60, "_response_deadline": now + 60})
            replies.append(handlers.render_tool_result_text(result))
        for number, text in enumerate(replies, 1):
            assert "Landing line %d." % number in text, text
        assert "holds the game" in replies[0] and "holds the game" in replies[1], replies
        assert "came back to where it started" in replies[2], replies[2]
    finally:
        game.close()


def _rewind(game, **params):
    deadline = time.monotonic() + 15
    result = handlers.handle_tool(game.ctx, "rewind", dict(params, format="text",
        _transport_deadline=deadline, _response_deadline=deadline))
    return result, handlers.render_tool_result_text(result)


def test_a_slow_landing_is_this_rewinds_not_the_previous_one(running_bridge, monkeypatch):  # noqa: F811
    game = virtual_rewinding_game(running_bridge, monkeypatch, landing_delay=2.5)
    try:
        # The previous rewind came back to its start; this one moves.
        game.frame(status=dict(HELD, rewind_hold=0, rewind_returned=True), new=True)
        result, text = _rewind(game)
        assert result.get("success"), text
        assert "Landing line 1." in text and "holds the game" in text, text
        assert "came back to where it started" not in text, text
    finally:
        game.close()


def test_a_rewind_recovered_after_later_rewinds_names_no_later_landing(running_bridge, monkeypatch):  # noqa: F811
    game = virtual_rewinding_game(running_bridge, monkeypatch, landing_delay=0.1)
    try:
        _, first = _rewind(game)
        nonce = game.log[0]["nonce"]
        assert "Landing line 1." in first
        _rewind(game)
        _, third = _rewind(game)
        assert "came back to where it started" in third
        result, recovered = _rewind(game, command_nonce=nonce)
        assert result.get("success") and len(game.log) == 3, recovered
        # Its landing is no longer the screen: the receipt, pointing to state().
        assert "came back to where it started" not in recovered and "Landing line 3." not in recovered
        assert "state()" in recovered, recovered
    finally:
        game.close()


def test_rewinds_sent_together_each_name_their_own_landing(running_bridge, monkeypatch):  # noqa: F811
    import re
    from vnflight import format as vf
    patch_text_interface(monkeypatch, ["mcp"])
    # A batch: each call follows the previous reply within ~0.2 s while every
    # landing arrives seconds after its receipt.
    game = virtual_rewinding_game(running_bridge, monkeypatch, landing_delay=1.5)
    try:
        texts = []
        for gap in (0.0, 0.2, 0.02):
            time.sleep(gap)
            texts.append(_rewind(game)[1])
        cursors = [re.search(r'transcript\(before="([^"]+)"\)', text) for text in texts]
        for number, (text, cursor) in enumerate(zip(texts, cursors), 1):
            assert "Landing line %d." % number in text and cursor is not None, text
        assert len({cursor.group(1) for cursor in cursors}) == 3
        assert "holds the game" in texts[0] and "holds the game" in texts[1]
        assert "came back to where it started" in texts[2]
    finally:
        game.close()


def _second_client(game):
    from types import SimpleNamespace
    from vnflight.client import BridgeClient
    return SimpleNamespace(ctx=handlers.HandlerContext(
        BridgeClient(game.client.bridge_url, credential=game.client.credential)))


def _hold_first_landing_read(game, monkeypatch, other_done):
    """Pause the first reply right after it reads its kept landing."""
    import threading
    read = game.client.rewind_landing
    landing_read = threading.Event()

    def paused(*args, **kwargs):
        landing = read(*args, **kwargs)
        if landing is not None and not landing_read.is_set():
            landing_read.set()
            assert other_done.wait(10)
        return landing

    monkeypatch.setattr(game.client, "rewind_landing", paused)
    return landing_read


def _install_release(game):
    def release(peer, command):
        peer.ev("command_result", command="release_rewind_hold", nonce=command["nonce"], success=True,
                released=True)
        peer.ev("dialogue", character="Guide", text="The player has continued.", mode="adv")
        peer.menu("continued", ["Later option A", "Later option B"])
    game.script["release_rewind_hold"] = release


def test_another_clients_rewind_meanwhile_does_not_change_this_reply(running_bridge, monkeypatch):  # noqa: F811
    import threading
    from concurrent.futures import ThreadPoolExecutor
    game = rewinding_game(running_bridge, monkeypatch, landing_delay=0.1)
    game.hold = 1  # This rewind moves (landing 2); the other one comes back (landing 3).
    other, other_done = _second_client(game), threading.Event()
    landing_read = _hold_first_landing_read(game, monkeypatch, other_done)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(_rewind, game)
            try:
                assert landing_read.wait(8)
                assert "came back to where it started" in _rewind(other)[1]
            finally:
                other_done.set()
            result, text = first.result(timeout=10)
        assert result.get("success")
        # Story is delivered in stream order: this landing, then the other
        # rewind's under its own rolled-back notice. What this rewind did is
        # its own: it moved, it did not come back to where it started.
        assert "Landing line 2." in text and "came back to where it started" not in text, text
        if "Landing line 3." in text:
            assert text.index("Landing line 2.") < text.index('landed: "Landing line 3."'), text
    finally:
        game.close()


def test_a_public_wait_meanwhile_does_not_change_the_kept_landing(running_bridge, monkeypatch):  # noqa: F811
    import threading
    from concurrent.futures import ThreadPoolExecutor
    game = rewinding_game(running_bridge, monkeypatch, landing_delay=0.1)
    _install_release(game)
    other, other_done = _second_client(game), threading.Event()
    landing_read = _hold_first_landing_read(game, monkeypatch, other_done)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(_rewind, game)
            try:
                assert landing_read.wait(8)
                waited = handlers.render_tool_result_text(
                    handlers.handle_tool(other.ctx, "wait", {"timeout": 4}))
                assert "Later option A" in waited, waited
            finally:
                other_done.set()
            _, text = first.result(timeout=10)
        assert "Landing line 1." in text, text
        if "The player has continued." in text:
            assert text.index("Landing line 1.") < text.index("The player has continued."), text
        _, recovered = _rewind(game, command_nonce=game.log[0]["nonce"])
        assert [command["name"] for command in game.log] == ["rewind", "release_rewind_hold"]
        assert "Landing line 1." in recovered, recovered
        assert "The player has continued." not in recovered and "Later option A" not in recovered, recovered
    finally:
        game.close()


@pytest.mark.parametrize("move_on", ["wait", "advance", "act"])
def test_the_same_nonce_always_describes_the_same_landing(running_bridge, monkeypatch, move_on):  # noqa: F811
    from vnflight import format as vf
    patch_text_interface(monkeypatch, ["mcp"])
    game = rewinding_game(running_bridge, monkeypatch, landing_delay=0.1)
    _install_release(game)

    def advance(peer, command):
        peer.ev("command_result", command="advance", nonce=command["nonce"], success=True)
        peer.ev("dialogue", character="Guide", text="The player has continued.", mode="adv")
        peer.menu("continued", ["Later option A", "Later option B"])

    game.script["advance"] = advance
    game.script["act"] = lambda peer, command: peer.ack_choice(command, "Later option A")
    try:
        _, first = _rewind(game)
        nonce = game.log[0]["nonce"]
        assert "Landing line 1." in first
        # The game moves on through real tool calls before the read back.
        if move_on == "advance":
            deadline = time.monotonic() + 15
            handlers.handle_tool(game.ctx, "advance", {"_transport_deadline": deadline,
                                                       "_response_deadline": deadline})
        # Read on until the new menu is shown (its story line may arrive in
        # an earlier read than the menu itself).
        shown = ""
        for _ in range(3):
            shown += handlers.render_tool_result_text(handlers.handle_tool(game.ctx, "wait", {"timeout": 4}))
            if "Later option A" in shown:
                break
        assert "Later option A" in shown, shown
        if move_on == "act":
            handlers.handle_tool(game.ctx, "act", {"target": "1", "result_timeout": 3})
        result, recovered = _rewind(game, command_nonce=nonce)
        assert result.get("success"), recovered
        assert "Landing line 1." in recovered and "holds the game" in recovered, recovered
        assert "player has continued" not in recovered and "Later option" not in recovered, recovered
        assert first.split('transcript(before="')[1][:20] in recovered
        _, again = _rewind(game, command_nonce=nonce)
        assert again == recovered
    finally:
        game.close()


def test_without_a_kept_landing_the_reply_points_to_state(running_bridge, monkeypatch):  # noqa: F811
    game = virtual_rewinding_game(running_bridge, monkeypatch, landing_delay=0.1)
    original = game.script["rewind"]

    def untagged(peer, command):
        # An older shim: neither the notice nor the frame names the command.
        peer.hold += 1
        peer.ev("command_result", command="rewind", nonce=command["nonce"], success=True, error=None)
        peer.ev("game_resumed", reason="rollback")
        peer.ev("dialogue", character="Harper", text="Untagged landing.", mode="adv")
        peer.frame(status=dict(HELD, rewind_hold=peer.hold), new=True)

    game.script["rewind"] = untagged
    try:
        deadline = time.monotonic() + 2.0
        result = handlers.handle_tool(game.ctx, "rewind", {"format": "text", "_result_deadline": deadline,
                                      "_transport_deadline": deadline, "_response_deadline": deadline})
        text = handlers.render_tool_result_text(result)
        assert result.get("success") and "Untagged landing." not in text and "state()" in text, text
    finally:
        game.script["rewind"] = original
        game.close()


def test_the_landing_read_passes_only_the_remaining_budget(
    running_bridge, monkeypatch, simulated_story_time
):
    game = rewinding_game(running_bridge, monkeypatch, landing_delay=0.1)
    observed = []

    def receipt_read(path, data, timeout=5.0):
        observed.append(timeout)
        return 200, {}

    monkeypatch.setattr(game.client, "_post", receipt_read)
    try:
        simulated_story_time.now = 0.0
        assert handlers._kept_rewind_landing(game.ctx, "some-nonce", 0.1) is None
        assert len(observed) == 1 and 0 < observed[0] <= 0.1, observed
    finally:
        game.close()


def test_three_rewinds_sent_together_holds_11_to_13(running_bridge, monkeypatch):  # noqa: F811
    import re
    from vnflight import format as vf
    patch_text_interface(monkeypatch, ["mcp"])
    # Three rewinds arrive about 0.1 s apart and run in order.
    # The third returns to its starting point.
    game = virtual_rewinding_game(running_bridge, monkeypatch, landing_delay=0.05, returned_from=13)
    game.hold = 10
    try:
        texts = []
        for gap in (0.0, 0.1, 0.1):
            time.sleep(gap)
            texts.append(_rewind(game)[1])
        for number, text in zip((11, 12, 13), texts):
            assert "Landing line %d." % number in text, text
        cursors = {re.search(r'transcript\(before="([^"]+)"\)', text).group(1) for text in texts}
        assert len(cursors) == 3
        assert "holds the game" in texts[0] and "holds the game" in texts[1]
        assert "came back to where it started" in texts[2] and "came back" not in texts[0] + texts[1]
    finally:
        game.close()


def _menu_landing(peer, command, rows):
    nonce = command["nonce"]
    peer.ev("command_result", command="rewind", nonce=nonce, success=True)
    peer.ev("game_resumed", reason="rollback", rewind_nonce=nonce)
    for index in range(rows):
        peer.ev("narration", text="Landing story row %03d." % index)
    peer.menu("restored", ["First gate", "Second gate"], status=dict(HELD, rewind_nonce=nonce, rewind_hold=1))


def _act(game, target):
    deadline = time.monotonic() + 6
    return handlers.handle_tool(game.ctx, "act", {"target": target, "result_timeout": 2,
                                                  "_transport_deadline": deadline, "_response_deadline": deadline})


def test_a_restored_menu_is_acted_on_by_the_number_the_rewind_printed(running_bridge, monkeypatch):  # noqa: F811
    game = virtual_rewinding_game(running_bridge, monkeypatch, landing_delay=0)
    game.script["rewind"] = lambda peer, command: _menu_landing(peer, command, 1)
    game.script["act"] = lambda peer, command: peer.ack_choice(command, "Second gate")
    try:
        _, text = _rewind(game, to="choice")
        assert "Landing story row 000." in text and "2: Second gate" in text, text
        result = _act(game, "2")
        # The game polls its command queue; give a submitted click time to
        # arrive before counting it (a refused one never arrives).
        deadline = time.monotonic() + 3
        while not any(command["name"] == "act" for command in game.log) and time.monotonic() < deadline:
            time.sleep(0.05)
        acts = [command for command in game.log if command["name"] == "act"]
        # Tells a missing menu, an unusable number and a click that never
        # reached the game apart.
        assert len(acts) == 1, dict(reply=text, act=handlers.render_tool_result_text(result),
                                    act_reason=result.get("reason"), commands=list(game.log))
    finally:
        game.close()


def test_a_long_landing_comes_back_whole_with_its_menu(running_bridge, monkeypatch):  # noqa: F811
    game = rewinding_game(running_bridge, monkeypatch, landing_delay=0)
    clicked = threading.Event()

    def acknowledge(peer, command):
        peer.ack_choice(command, "Second gate")
        clicked.set()

    game.script["rewind"] = lambda peer, command: _menu_landing(peer, command, 68)
    game.script["act"] = acknowledge
    game.script["release_rewind_hold"] = lambda peer, command: peer.ev(
        "command_result", command="release_rewind_hold", nonce=command["nonce"], success=True, released=True)
    try:
        _, text = _rewind(game, to="choice")
        assert "Landing story row 000." in text and "Landing story row 067." in text, text[-600:]
        assert text.index("Landing story row 067.") < text.index("2: Second gate"), text[-600:]
        # No hold-releasing wait was needed: the printed number clicks. The
        # act ends the hold only once it ran.
        result = _act(game, "2")
        # A real worker polls the command queue independently of the reply.
        assert clicked.wait(5), (handlers.render_tool_result_text(result), game.log)
        names = [command["name"] for command in game.log]
        assert names.count("act") == 1, names
        assert "release_rewind_hold" not in names[:names.index("act")], names
    finally:
        game.close()


@pytest.mark.parametrize("rows", [1, 68])
@pytest.mark.parametrize("returned", [True, False])
def test_what_the_rewind_did_survives_paging_its_landing(running_bridge, monkeypatch, rows, returned):  # noqa: F811
    game = rewinding_game(running_bridge, monkeypatch, landing_delay=0)

    def rewind(peer, command):
        nonce = command["nonce"]
        peer.ev("command_result", command="rewind", nonce=nonce, success=True)
        peer.ev("game_resumed", reason="rollback", rewind_nonce=nonce)
        for index in range(rows):
            peer.ev("narration", text="Landing row %s." % index)
        peer.menu("restored", ["First gate", "Second gate"],
                  status=dict(HELD, rewind_nonce=nonce, rewind_hold=1, rewind_returned=returned))

    game.script["rewind"] = rewind
    try:
        result, text = _rewind(game)
        assert ("came back to where it started" in text) is returned, text[-400:]
        assert (result.get("message") == "Rewound one step.") is (not returned), result.get("message")
        assert "Landing row %s." % (rows - 1) in text and "2: Second gate" in text, text[-400:]
    finally:
        game.close()


def test_a_menu_after_more_landing_story_waits_for_that_story(running_bridge, monkeypatch):  # noqa: F811
    game = rewinding_game(running_bridge, monkeypatch, landing_delay=0)

    def rewind(peer, command):
        # Under the same hold: the landing frame, then a line, then a menu.
        nonce = command["nonce"]
        held = dict(HELD, rewind_nonce=nonce, rewind_hold=1)
        peer.ev("command_result", command="rewind", nonce=nonce, success=True)
        peer.ev("game_resumed", reason="rollback", rewind_nonce=nonce)
        peer.ev("narration", text="Initial landing.")
        peer.frame(status=held, new=True)
        peer.ev("narration", text="The second gate has closed.")
        peer.menu("restored", ["First gate", "Second gate"], status=held)

    game.script["rewind"] = rewind
    game.script["act"] = lambda peer, command: peer.ack_choice(command, "Second gate")
    try:
        _, text = _rewind(game, to="choice")
        # The line before the later menu is delivered first, then the menu.
        assert "Initial landing." in text, text
        if "Second gate" in text:
            assert text.index("The second gate has closed.") < text.index("Second gate"), text
    finally:
        game.close()


def test_story_unread_before_the_rewind_comes_first_in_its_reply(running_bridge, monkeypatch):  # noqa: F811
    game = rewinding_game(running_bridge, monkeypatch, landing_delay=0)
    game.script["rewind"] = lambda peer, command: _menu_landing(peer, command, 1)
    game.script["act"] = lambda peer, command: peer.ack_choice(command, "Second gate")
    try:
        game.ev("narration", text="Old branch line the agent never read.")
        time.sleep(0.2)
        _, text = _rewind(game, to="choice")
        # In stream order: the unread line, the rolled-back notice, the landing, the menu.
        order = [text.index("Old branch line the agent never read."), text.index("Game rolled back"),
                 text.index("Landing story row 000."), text.index("2: Second gate")]
        assert order == sorted(order), text
        waited = handlers.render_tool_result_text(handlers.handle_tool(game.ctx, "wait", {"timeout": 1}))
        assert "Old branch line" not in waited, waited
    finally:
        game.close()


def test_a_status_row_before_the_menu_is_in_the_rewind_reply(running_bridge, monkeypatch):  # noqa: F811
    game = rewinding_game(running_bridge, monkeypatch, landing_delay=0)

    def rewind(peer, command):
        nonce = command["nonce"]
        held = dict(HELD, rewind_nonce=nonce, rewind_hold=1)
        peer.ev("command_result", command="rewind", nonce=nonce, success=True)
        peer.ev("game_resumed", reason="rollback", rewind_nonce=nonce)
        peer.ev("narration", text="Initial landing.")
        peer.frame(status=held, new=True)
        peer.ev("stats_update", stats=dict(Gold=5), changed=dict(Gold=[4, 5]))
        peer.menu("restored", ["First gate", "Second gate"], status=held)

    game.script["rewind"] = rewind
    game.script["act"] = lambda peer, command: peer.ack_choice(command, "Second gate")
    try:
        _, text = _rewind(game, to="choice")
        assert "Gold" in text and text.index("Gold") < text.index("2: Second gate"), text
        acted = handlers.render_tool_result_text(_act(game, "2"))
        assert "Gold" not in acted, acted
    finally:
        game.close()


def test_a_menu_landing_read_back_says_it_landed_on_a_menu(running_bridge, monkeypatch):  # noqa: F811
    game = rewinding_game(running_bridge, monkeypatch, landing_delay=0)
    game.script["rewind"] = lambda peer, command: _menu_landing(peer, command, 1)
    try:
        _rewind(game, to="choice")
        _, recovered = _rewind(game, command_nonce=game.log[0]["nonce"])
        assert "restored menu" in recovered and "advance()" not in recovered, recovered
    finally:
        game.close()


def test_a_shim_that_tags_no_landing_is_not_waited_out(running_bridge, monkeypatch):  # noqa: F811
    game = virtual_rewinding_game(running_bridge, monkeypatch, landing_delay=0)

    def untagged(peer, command):
        peer.hold += 1
        peer.ev("command_result", command="rewind", nonce=command["nonce"], success=True, error=None)
        peer.ev("game_resumed", reason="rollback")
        peer.ev("dialogue", character="Harper", text="Untagged landing.", mode="adv")
        peer.frame(status=dict(HELD, rewind_hold=peer.hold), new=True)

    game.script["rewind"] = untagged
    try:
        started = time.monotonic()
        result, text = _rewind(game)
        assert result.get("success") and "state()" in text, text
        assert time.monotonic() - started < 3.5
    finally:
        game.close()


@pytest.mark.parametrize("event,read_fails", [
    ("narration", False), ("notification", False), ("narration", True), ("notification", True)])
def test_a_menu_after_its_visible_line_is_offered_only_after_that_line(
        running_bridge, monkeypatch, event, read_fails):  # noqa: F811
    game = rewinding_game(running_bridge, monkeypatch, landing_delay=0)
    read = game.client._get
    failures = []

    def get(path, *args, **kwargs):
        # One failed state read while the reply reads its landing.
        if read_fails and path == "/state" and game.log and not failures:
            failures.append(path)
            return 503, {}
        return read(path, *args, **kwargs)

    def rewind(peer, command):
        nonce = command["nonce"]
        held = dict(HELD, rewind_nonce=nonce, rewind_hold=1)
        peer.ev("command_result", command="rewind", nonce=nonce, success=True)
        peer.ev("game_resumed", reason="rollback", rewind_nonce=nonce)
        peer.ev("narration", text="Initial landing.")
        peer.frame(status=held, new=True)
        peer.ev(event, text="The toll has doubled.")
        peer.menu("restored", ["Pay toll", "Turn back"], status=held)

    monkeypatch.setattr(game.client, "_get", get)
    game.script["rewind"] = rewind
    game.script["act"] = lambda peer, command: peer.ack_choice(command, "Pay toll")
    game.script["release_rewind_hold"] = lambda peer, command: peer.ev(
        "command_result", command=command["name"], nonce=command["nonce"], success=True, released=True)
    try:
        _, shown = _rewind(game, to="choice")
        _act(game, "1")
        clicks = [command for command in game.log if command["name"] == "act"]
        # Never a menu (or a click on it) ahead of the line before it.
        assert "1: Pay toll" not in shown or (
            "The toll has doubled." in shown
            and shown.index("The toll has doubled.") < shown.index("1: Pay toll")), shown
        assert not clicks or "The toll has doubled." in shown, shown
    finally:
        game.close()


@pytest.mark.parametrize("disconnect", [False, True])
def test_what_the_rewind_did_survives_a_failed_screen_read(running_bridge, monkeypatch, disconnect):  # noqa: F811
    import socket
    from urllib.parse import urlsplit, urlunsplit
    game = rewinding_game(running_bridge, monkeypatch, landing_delay=0.1, returned_from=1)
    landing = game.client.rewind_landing
    kept = []
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        nowhere = "127.0.0.1:%s" % unused.getsockname()[1]
        request = game.client._request

        def transport(method, url, *args, **kwargs):
            # After the landing record arrives, the bridge is unreachable.
            if disconnect and kept:
                url = urlunsplit(urlsplit(url)._replace(netloc=nowhere))
            return request(method, url, *args, **kwargs)

        def read_landing(*args, **kwargs):
            record = landing(*args, **kwargs)
            if record is not None:
                kept.append(record)
            return record

        monkeypatch.setattr(game.client, "rewind_landing", read_landing)
        monkeypatch.setattr(game.client, "_request", transport)
        try:
            result, text = _rewind(game)
            assert kept and kept[0]["status"]["rewind_returned"] is True
            assert result.get("message") != "Rewound one step.", text
            assert "came back to where it started" in text, text
            if disconnect:
                assert "state()" in text, text
        finally:
            game.close()


def _menu_rewind_after(peer, command, delay):
    nonce = command["nonce"]
    peer.ev("command_result", command="rewind", nonce=nonce, success=True)

    def emit():
        peer.ev("game_resumed", reason="rollback", rewind_nonce=nonce)
        peer.ev("narration", text="The toll has doubled.")
        peer.menu("restored", ["Pay toll", "Turn back"], status=dict(HELD, rewind_nonce=nonce, rewind_hold=1))

    if hasattr(peer, "after") and delay > 0:
        peer.after(delay, emit)
    else:
        if delay > 0:
            time.sleep(delay)
        emit()


def _keep_landing_reads(game, monkeypatch, kept, before=None):
    receipt = game.client.rewind_landing

    def read_landing(*args, **kwargs):
        if before is not None:
            before()
        record = receipt(*args, **kwargs)
        if record:
            kept.append(record)
        return record

    monkeypatch.setattr(game.client, "rewind_landing", read_landing)


@pytest.mark.parametrize("disconnect", [True, False])
def test_a_menu_landing_points_to_state_for_its_controls(running_bridge, monkeypatch, disconnect):  # noqa: F811
    import socket
    from urllib.parse import urlsplit, urlunsplit
    game = rewinding_game(running_bridge, monkeypatch, landing_delay=0)
    game.script["rewind"] = lambda p, c: _menu_rewind_after(p, c, 0.1 if disconnect else 3.8)
    game.script["act"] = lambda p, c: p.ack_choice(c, "Turn back")
    kept = []
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        nowhere = "127.0.0.1:%s" % unused.getsockname()[1]
        request = game.client._request

        def transport(method, url, *args, **kwargs):
            if disconnect and kept:
                url = urlunsplit(urlsplit(url)._replace(netloc=nowhere))
            return request(method, url, *args, **kwargs)

        _keep_landing_reads(game, monkeypatch, kept)
        monkeypatch.setattr(game.client, "_request", transport)
        try:
            result, text = _rewind(game, to="choice")
            assert kept[0]["pending_type"] == "choice_request"
            if disconnect:
                assert "state()" in text
                assert "advance() to continue" not in text, text
            else:
                assert text.index("The toll has doubled.") < text.index("2: Turn back"), text
                _act(game, "2")
                assert [c["args"]["id"] for c in game.log if c["name"] == "act"] == ["2"]
                # Clicked while held: the act ends the hold only once it ran.
                names = [c["name"] for c in game.log]
                assert "release_rewind_hold" not in names[:names.index("act")], names
        finally:
            game.close()


def test_reads_after_the_landing_fit_the_response_deadline(running_bridge, monkeypatch):  # noqa: F811
    game = virtual_rewinding_game(running_bridge, monkeypatch, landing_delay=0)
    game.script["rewind"] = lambda p, c: _menu_rewind_after(p, c, 0.7)
    get = game.client._get
    reads = []
    kept = []

    def slow_state(path, params=None, timeout=5.0):
        if kept and path == "/state":
            remaining = deadline - time.monotonic()
            reads.append((round(remaining, 2), round(timeout, 2)))
            delay = 1.4
            time.sleep(min(timeout, delay))
            if timeout < delay:
                return 0, {}
        return get(path, params=params, timeout=timeout)

    _keep_landing_reads(game, monkeypatch, kept)
    monkeypatch.setattr(game.client, "_get", slow_state)
    try:
        deadline = time.monotonic() + 1.8
        result = handlers.handle_tool(game.ctx, "rewind", dict(to="choice", format="text",
                                      _transport_deadline=deadline, _response_deadline=deadline))
        overrun = time.monotonic() - deadline
        assert kept and reads and result.get("success"), (kept, reads, result)
        assert overrun < 0.25, (round(overrun, 2), reads)
        # The read stopped before the landing: the game went back, and the
        # reply does not pass off an earlier screen as where it is.
        text = handlers.render_tool_result_text(result)
        assert "stopped before showing where it landed" in text and "state()" in text, text
    finally:
        game.close()


def test_a_marker_read_before_the_landing_rows_still_delivers_them(running_bridge, monkeypatch):  # noqa: F811
    import threading
    game = rewinding_game(running_bridge, monkeypatch, landing_delay=0)
    command_finished = threading.Event()
    kept = []

    def rewind(peer, cmd):
        # The client reads the rolled-back notice before the game shows the
        # landing line and its menu.
        nonce = cmd["nonce"]
        peer.ev("command_result", command="rewind", nonce=nonce, success=True)
        peer.ev("game_resumed", reason="rollback", rewind_nonce=nonce)
        assert command_finished.wait(4)
        peer.ev("narration", text="The toll has doubled.")
        peer.menu("restored", ["Pay toll", "Turn back"], status=dict(HELD, rewind_nonce=nonce, rewind_hold=1))

    game.script["rewind"] = rewind
    _keep_landing_reads(game, monkeypatch, kept, before=command_finished.set)
    try:
        _, text = _rewind(game, to="choice")
        assert kept[0]["pending_type"] == "choice_request"
        assert any(row.get("text") == "The toll has doubled." for row in kept[0]["rows"])
        assert "The toll has doubled." in text and "2: Turn back" in text, text
    finally:
        command_finished.set()
        game.close()


def test_an_empty_screen_read_keeps_what_the_rewind_did(running_bridge, monkeypatch):  # noqa: F811
    game = rewinding_game(running_bridge, monkeypatch, landing_delay=0)
    kept = []
    _keep_landing_reads(game, monkeypatch, kept)
    read = game.client.game_state

    def degraded(*args, **kwargs):
        # After the landing is kept, the screen's state cannot be read.
        return None if kept else read(*args, **kwargs)

    monkeypatch.setattr(game.client, "game_state", degraded)
    try:
        result, text = _rewind(game)
        assert kept and result.get("success"), text
        assert "holds the game" in text and "state()" in text, text
    finally:
        game.close()


def test_a_players_own_hold_does_not_stand_in_for_a_slow_landing(running_bridge, monkeypatch):  # noqa: F811
    game = virtual_rewinding_game(running_bridge, monkeypatch, landing_delay=0)
    landing = game.script["rewind"]

    def rewind(peer, command):
        # The game was held by the player's own rollback (no command names
        # it); it republishes that frame after the receipt, and this
        # rewind's landing comes later than a second.
        nonce = command["nonce"]
        peer.ev("command_result", command="rewind", nonce=nonce, success=True)
        peer.frame(status=dict(HELD, rewind_hold=7), new=True)

        def finish():
            peer.ev("game_resumed", reason="rollback", rewind_nonce=nonce)
            peer.ev("dialogue", character="Harper", text="The slow landing.", mode="adv")
            peer.frame(status=dict(HELD, rewind_hold=8, rewind_nonce=nonce), new=True)

        peer.after(1.5, finish)

    game.script["rewind"] = rewind
    try:
        result, text = _rewind(game)
        assert result.get("success") and "The slow landing." in text and "holds the game" in text, text
    finally:
        game.script["rewind"] = landing
        game.close()


@pytest.mark.parametrize("abandoned_by", ["released", "player_rollback", "load"])
def test_a_landing_that_will_not_be_kept_is_not_waited_out(running_bridge, monkeypatch, abandoned_by):  # noqa: F811
    game = virtual_rewinding_game(running_bridge, monkeypatch, landing_delay=0)

    def rewind(peer, command):
        nonce = command["nonce"]
        peer.ev("command_result", command="rewind", nonce=nonce, success=True)
        if abandoned_by == "released":
            # The hold was released before the landing's frame.
            peer.ev("game_resumed", reason="rollback", rewind_nonce=nonce)
            peer.ev("dialogue", character="Harper", text="Released landing.", mode="adv")
            peer.frame(status=dict(HELD, pause_reason=None), new=True)
        elif abandoned_by == "player_rollback":
            peer.ev("game_resumed", reason="rollback")
            peer.frame(status=dict(HELD, rewind_hold=3), new=True)
        else:
            peer.ev("game_resumed", reason="load")

    game.script["rewind"] = rewind
    try:
        started = time.monotonic()
        result, text = _rewind(game)
        assert result.get("success") and "state()" in text, text
        assert time.monotonic() - started < 1.5, text
        assert game.client.rewind_landing(game.log[0]["nonce"]) == {"abandoned": True}
    finally:
        game.close()


@pytest.mark.parametrize("returned", [False, True])
@pytest.mark.parametrize("transition", ["stay", "title", "free"])
def test_a_screen_known_gone_takes_no_hold_from_the_landing(running_bridge, monkeypatch, transition,
                                                            returned):  # noqa: F811
    game = rewinding_game(running_bridge, monkeypatch, landing_delay=0, returned_from=1 if returned else 3)
    landing = game.client.rewind_landing
    done = []

    def read(*args, **kwargs):
        # Right after the landing is kept, the game leaves to the title or
        # the slot is freed, before the reply's read.
        stored = landing(*args, **kwargs)
        if stored and not done:
            done.append(stored)
            if transition == "title":
                game.ev("left_to_title")
            elif transition == "free":
                assert running_bridge.slots.free(game.client.credential.binding.slot_id)
        return stored

    monkeypatch.setattr(game.client, "rewind_landing", read)
    try:
        result, text = _rewind(game)
        assert done and result.get("success"), text
        assert "Landing line 1." in text, text
        # What the rewind did stays said, whatever followed it.
        assert ("came back to where it started" in text) is returned, text
        if transition == "stay" and not returned:
            assert "holds the game" in text
        elif transition == "stay":
            pass
        else:
            if transition == "title":
                assert "Returned to the title." in text, text
            else:
                assert result.get("stream_closed") is True, text
            for rendered in (result, result.get("_data") or {}, result.get("wait") or {},
                             (result.get("wait") or {}).get("_data") or {}):
                assert not (rendered.get("playback_status") or {}).get("rewind_hold"), text
            assert "holds the game" not in text and "advance()" not in text, text
            # The screen it came back to is gone: no step to take there.
            assert "continue from here" not in text and "wait()" not in text, text
    finally:
        game.close()


def test_a_rewind_right_after_an_unwaited_act_delivers_its_landing(running_bridge, monkeypatch):  # noqa: F811
    # LLtQ: act("Done", wait=false) on the class chooser, ~2 s, rewind().
    # The act's own story is still unread when the rewind lands back on the
    # chooser; the reply must read through the rolled-back notice to the
    # restored chooser, not stop with the act's story.
    game = rewinding_game(running_bridge, monkeypatch, landing_delay=0)
    game.menu("chooser", ["Done", "Back"])

    def done(peer, command):
        peer.ack_choice(command, "Done")
        peer.ev("narration", text="Week 1 - Morning")
        # The act settles on the next decision; later story is not its own.
        peer.menu("week", ["Skills", "Mood"])
        time.sleep(0.3)
        peer.ev("narration", text="Week 1")
        peer.frame(status=dict(HELD, pause_reason=None), new=True)

    def rewind(peer, command):
        nonce = command["nonce"]
        peer.ev("command_result", command="rewind", nonce=nonce, success=True)
        time.sleep(0.5)  # The rollback itself takes the game a moment.
        peer.ev("game_resumed", reason="rollback", rewind_nonce=nonce,
                landed_after=dict(who=None, what="Come. Your maids are waiting."))
        peer.menu("restored", ["Done", "Back"], status=dict(HELD, rewind_nonce=nonce, rewind_hold=1))

    game.script["act"] = done
    game.script["rewind"] = rewind
    try:
        shown = handlers.render_tool_result_text(handlers.handle_tool(game.ctx, "wait", {"timeout": 3}))
        assert "1: Done" in shown, shown
        handlers.handle_tool(game.ctx, "act", {"target": "1", "wait": False})
        time.sleep(1.0)
        _, text = _rewind(game)
        assert "Game rolled back" in text and "2: Back" in text, text
        assert text.index("Week 1 - Morning") < text.index("Game rolled back"), text
    finally:
        game.close()


def test_an_earlier_refused_act_does_not_swallow_the_rewinds_story(running_bridge, monkeypatch):  # noqa: F811
    # act(wait=False), the game refuses it, then rewind(): the rewind's read
    # drains that act's refusal too. The refusal is the act's, said on its own
    # line; the landing's story and menu are delivered.
    from vnflight.action_outcome import action_outcome
    game = rewinding_game(running_bridge, monkeypatch, landing_delay=0)
    game.menu("chooser", ["Done", "Back"])

    def done(peer, cmd):
        peer.ev("command_result", command="act", nonce=cmd["nonce"], success=True,
                execution_pending=True, resolved_as="choice", label="Done")
        time.sleep(0.35)
        peer.ev("command_result", command="act", nonce=cmd["nonce"], success=False,
                execution_pending=False, execution_applied=False, click_executed=False,
                reason="choice_withdrawn", error="The source screen closed.")
        peer.ev("narration", text="The clock struck noon.")
        peer.menu("midday", ["Lunch", "Work"])

    def rewind(peer, cmd):
        nonce = cmd["nonce"]
        peer.ev("command_result", command="rewind", nonce=nonce, success=True)
        time.sleep(0.25)
        peer.ev("game_resumed", reason="rollback", rewind_nonce=nonce)
        peer.ev("narration", text="The clock showed eleven.")
        peer.menu("restored", ["First", "Second"], status=dict(HELD, rewind_nonce=nonce, rewind_hold=1))

    game.script.update(act=done, rewind=rewind)
    try:
        handlers.handle_tool(game.ctx, "wait", {"timeout": 3})
        handlers.handle_tool(game.ctx, "act", {"target": "1", "wait": False})
        time.sleep(0.6)
        result, text = _rewind(game)
        assert result.get("success") and action_outcome(result) == "applied", text
        assert "The clock showed eleven." in text and "2: Second" in text, text
        assert "was refused: The source screen closed." in text, text
        assert result["earlier_action"]["action_nonce"] == game.log[0]["nonce"]
    finally:
        game.close()


def test_a_read_that_raises_after_reading_rows_leaves_them_for_the_next_wait(
        running_bridge, monkeypatch):  # noqa: F811
    game = rewinding_game(running_bridge, monkeypatch, landing_delay=0)
    kept = []
    _keep_landing_reads(game, monkeypatch, kept)
    present = handlers._present_read
    raised = []

    def failing(*args, **kwargs):
        # The reply's read fails after the client handed it the landing rows.
        if kept and not raised:
            raised.append(True)
            raise RuntimeError("composition failed")
        return present(*args, **kwargs)

    from vnflight import wait_handlers as _wait_handlers
    monkeypatch.setattr(_wait_handlers, "_present_read", failing)
    try:
        result, text = _rewind(game)
        assert raised and result.get("success") and "state()" in text, text
        assert "Landing line 1." not in text, text
        later = handlers.render_tool_result_text(handlers.handle_tool(game.ctx, "wait", {"timeout": 2}))
        assert "Landing line 1." in later, later
    finally:
        game.close()


@pytest.mark.parametrize("fmt", ["text", "json"])
def test_a_landing_longer_than_its_kept_record_says_what_recovery_omits(running_bridge, monkeypatch, fmt):  # noqa: F811
    import json
    import re
    from vnflight.mcp import _mcp_result_text
    game = rewinding_game(running_bridge, monkeypatch, landing_delay=0)
    game.script["rewind"] = lambda peer, command: _menu_landing(peer, command, 68)
    try:
        _, original = _rewind(game, to="choice")
        assert "Landing story row 067." in original, original[-400:]
        nonce = game.log[0]["nonce"]
        assert game.client.rewind_landing(nonce)["truncated"] is True
        params = dict(to="choice", command_nonce=nonce)
        recovered, _ = _rewind(game, **params)
        text = _mcp_result_text("rewind", dict(params, format=fmt), recovered, fmt)
        if fmt == "json":
            text = json.loads(text)["warning"]
        assert "omitted" in text, text
        # The notice names where the rest is: the transcript after the last kept row.
        after = re.search(r'transcript\(after="([0-9a-f]+)"\)', text).group(1)
        rest = handlers.handle_tool(game.ctx, "transcript", {"after": after, "last": 20})
        shown = re.findall(r"Landing story row ([0-9]{3})", rest["text"])
        assert shown and shown[-1] == "067", rest["text"]
        assert sum(command["name"] == "rewind" for command in game.log) == 1
    finally:
        game.close()


def test_a_raw_rewind_read_back_by_nonce_shows_its_landing(running_bridge, monkeypatch, capsys, tmp_path):  # noqa: F811
    # The CLI's same-nonce retry for a rewind is `cmd rewind ... --command-nonce`.
    from types import SimpleNamespace
    from vnflight import cli
    game = rewinding_game(running_bridge, monkeypatch, landing_delay=0)
    try:
        _, original = _rewind(game)
        assert "Landing line 1." in original
        nonce = game.log[0]["nonce"]
        session = SimpleNamespace(bridge_url=game.client.bridge_url, slot_prefix=game.client.slot_prefix,
                                  session_runtime=SimpleNamespace(path=tmp_path / "session.json"))
        monkeypatch.setattr(cli.sys, "argv", [cli.__file__])
        advice = cli._cli_command_retry_guidance(cli.build_parser().parse_args(["rewind"]), session,
                                                 {"acceptance_unknown": True, "command_nonce": nonce}, "rewind", {})
        assert "cmd rewind --command-nonce" in advice["retry_command"]
        monkeypatch.setattr(cli, "_make_session", lambda *_: game.client)
        monkeypatch.setattr(cli, "_cli_context", lambda *_: game.ctx)
        monkeypatch.setattr(cli, "_save_session", lambda *_: None)
        capsys.readouterr()
        rc = cli.cmd_cmd(cli.build_parser().parse_args(["cmd", "rewind", "--command-nonce", nonce]), {})
        out = capsys.readouterr().out
        assert rc == 0 and "Landing line 1." in out, out
        raw = handlers.handle_tool(game.ctx, "command", dict(name="rewind", args={}, command_nonce=nonce))
        from vnflight.mcp import _mcp_result_text
        for fmt in ("text", "json"):
            assert "Landing line 1." in _mcp_result_text("command", {"format": fmt}, raw, fmt)
        assert len(game.log) == 1
    finally:
        game.close()


def test_an_act_on_the_landing_releases_the_rewind_hold(running_bridge, monkeypatch):  # noqa: F811
    """The act that leaves the landing ends its hold, after it ran; no later reply claims it."""
    from scripted_game import AUTO
    game = rewinding_game(running_bridge, monkeypatch, landing_delay=0)
    game.script["rewind"] = lambda peer, command: _menu_landing(peer, command, 1)

    def act(peer, command):
        peer.ack_choice(command, "Second gate")
        # The branch runs; the game keeps the rewind's hold on its first line
        # (the restored screen the act left never released it).
        peer.ev("narration", text="The branch begins.")
        peer.frame(status=dict(HELD, rewind_hold=1), new=True)

    def release(peer, command):
        released = (command.get("args") or {}).get("hold") == 1
        peer.ev("command_result", command="release_rewind_hold", nonce=command["nonce"], success=True,
                released=released)
        if released:
            peer.frame(status=AUTO, new=True)
            peer.ev("narration", text="The branch goes on.")
            peer.menu("onward", ["Onward A", "Onward B"])

    game.script["act"] = act
    game.script["release_rewind_hold"] = release
    try:
        _, landed = _rewind(game, to="choice")
        assert "2: Second gate" in landed and "held" in landed, landed
        acted = handlers.render_tool_result_text(_act(game, "2"))
        names = [command["name"] for command in game.log]
        assert names == ["rewind", "act", "release_rewind_hold"], names
        assert "holds the game" not in acted, acted
        deadline = time.monotonic() + 6
        state = handlers.render_tool_result_text(handlers.handle_tool(game.ctx, "state", {
            "format": "text", "_transport_deadline": deadline, "_response_deadline": deadline}))
        assert "holds the game" not in state, state
    finally:
        game.close()


def test_an_act_never_releases_a_newer_rewinds_hold(running_bridge, monkeypatch):  # noqa: F811
    """The act owns the hold it was admitted on; a rewind's hold installed meanwhile stays."""
    from scripted_game import AUTO
    game = rewinding_game(running_bridge, monkeypatch, landing_delay=0)
    game.script["rewind"] = lambda peer, command: _menu_landing(peer, command, 1)

    def act(peer, command):
        peer.ack_choice(command, "Second gate")
        # A later rewind has installed a fresh hold before the host reads state again.
        peer.frame(status=dict(HELD, rewind_hold=2), new=True)

    def release(peer, command):
        released = command["args"]["hold"] == 2
        peer.ev("command_result", command="release_rewind_hold", nonce=command["nonce"],
                success=True, released=released)
        if released:
            peer.frame(status=AUTO, new=True)
            peer.menu("next", ["Other A", "Other B"])

    game.script.update(act=act, release_rewind_hold=release)
    try:
        _, landed = _rewind(game, to="choice")
        assert "2: Second gate" in landed
        _act(game, "2")
        released = [c["args"]["hold"] for c in game.log if c["name"] == "release_rewind_hold"]
        assert 2 not in released, released
    finally:
        game.close()


def test_a_slow_act_confirmed_in_its_reply_releases_its_hold(running_bridge, monkeypatch):  # noqa: F811
    """Confirmed only by the reply's settle, the act still releases the hold it was admitted on."""
    from scripted_game import AUTO
    game = virtual_rewinding_game(running_bridge, monkeypatch, landing_delay=0)
    game.script["rewind"] = lambda peer, command: _menu_landing(peer, command, 1)

    def act(peer, command):
        def finish():
            peer.ack_choice(command, "Second gate")
            peer.ev("narration", text="Branch started.")
            peer.frame(status=dict(HELD, rewind_hold=1), new=True)

        peer.after(2.6, finish)

    def release(peer, command):
        released = command["args"]["hold"] == 1
        peer.ev("command_result", command="release_rewind_hold", nonce=command["nonce"],
                success=True, released=released)
        if released:
            peer.frame(status=AUTO, new=True)

    game.script.update(act=act, release_rewind_hold=release)
    try:
        _, landed = _rewind(game, to="choice")
        assert "2: Second gate" in landed
        deadline = time.monotonic() + 14
        result = handlers.handle_tool(game.ctx, "act", dict(target="2", result_timeout=9,
                                      _response_deadline=deadline, _transport_deadline=deadline))
        assert result.get("transaction_state") in ("applied", "settled"), result
        released = [c["args"]["hold"] for c in game.log if c["name"] == "release_rewind_hold"]
        assert released == [1], (result["transaction_state"], released)
        assert "holds the game" not in handlers.render_tool_result_text(result)
    finally:
        game.close()


@pytest.mark.parametrize('which', ['url', 'toggle', 'branch', 'other', 'branch_after_gap',
                                    'notification', 'screen_text', 'text_overlay', 'adapter', 'vnflight'])
@pytest.mark.parametrize('fmt', ['text', 'json', 'debug'])
def test_rewind_hold_only_released_by_story_moving_navigation(running_bridge, monkeypatch, which, fmt):
    from scripted_game import AUTO
    from test_load_screen_decision_wait import ROWS, BUTTONS, SCREEN

    game = rewinding_game(running_bridge, monkeypatch, landing_delay=0)

    kind = 'other' if which == 'other' else 'nav'
    moved = which.startswith('branch')

    saved = {}
    def rewind(peer, cmd):
        nonce = cmd['nonce']
        peer.ev('command_result', command='rewind', nonce=nonce, success=True)
        peer.ev('game_resumed', reason='rollback', rewind_nonce=nonce)
        peer.ev('narration', text='A held line.')
        action = 'OpenURL' if which == 'url' else 'ToggleVariable'
        nav = dict(category='other' if kind == 'other' else 'navigation', screen='hud', action_strs=[action])
        rows = [dict(ROWS[0], type=kind, action_names=[action], **nav)]
        buttons = [dict(BUTTONS[0], actions=[action], **nav)]
        saved.update(rows=rows, buttons=buttons)
        peer.ev('screen_content', **dict(SCREEN, screens=['hud'], interactions=rows, buttons=buttons))
        peer.frame(rows, buttons, status=dict(HELD, rewind_hold=1, rewind_nonce=nonce), new=True)

    def act(peer, cmd):
        identity = dict(command='act', nonce=cmd['nonce'], success=True,
                        resolved_as='button', interaction_type=kind)
        peer.ev('command_result', execution_pending=True, **identity)
        if which == 'url':
            identity.update(external_link_returned=True, urls=['https://example.invalid/returned'],
                            opened=False, story_entry=False)
        peer.ev('command_result', execution_pending=False, label='Toolkit', wait_after_action=False,
                click_executed=which != 'url', execution_applied=which != 'url', **identity)
        if which in ('notification', 'screen_text', 'text_overlay', 'adapter', 'vnflight'):
            if which in ('adapter', 'vnflight'):
                peer.ev('narration', source=which, text='Sound on.')
            elif which == 'screen_text':
                peer.ev('screen_text', texts=['Use arrows to scroll.'], screens=['help'])
            else:
                peer.ev(which, text='Sound on.')
            peer.frame(saved['rows'], saved['buttons'], status=dict(HELD, rewind_hold=1), new=False)
        if moved:
            peer.ev('narration', text='Branch started.')
            peer.frame(status=dict(HELD, rewind_hold=1), new=True)

    def release(peer, cmd):
        peer.ev('command_result', command='release_rewind_hold', nonce=cmd['nonce'], success=True, released=True)
        peer.frame(status=AUTO, new=True)

    game.script.update(rewind=rewind, act=act, release_rewind_hold=release)
    try:
        if which == 'branch_after_gap':
            game.ev('ending', replay=True)  # Dropped by the bridge, advancing only the shim clock.
        _rewind(game)
        handlers.handle_tool(game.ctx, 'state', {})
        # Account for requested polling delays but not scheduler stalls in
        # the loopback HTTP calls. Keep the four-second result budget, and
        # let the real game thread service both the click and the release.
        from types import SimpleNamespace
        from vnflight import client, settle
        now = time.monotonic()

        def sleep(delay):
            nonlocal now
            time.sleep(delay)
            now += delay

        from clock_helpers import HANDLER_CLOCK_MODULES, install_clock

        clock = SimpleNamespace(**dict(vars(time), monotonic=lambda: now, sleep=sleep))
        install_clock(monkeypatch, clock, (*HANDLER_CLOCK_MODULES, client, settle))
        result = handlers.handle_tool(game.ctx, 'act', dict(target='Toolkit', result_timeout=4, format=fmt))
        assert result.get('transaction_state') in ('applied', 'settled'), result
        releases = [cmd['args']['hold'] for cmd in game.log if cmd['name'] == 'release_rewind_hold']
        assert releases == ([1] if moved else []), result
    finally:
        game.close()
