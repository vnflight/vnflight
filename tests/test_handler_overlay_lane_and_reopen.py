"""Transactional act, scripted bridge contract, presentation-lane concurrency, and overlay reopen handler tests."""

from credential_helpers import scripted_credential
import threading
import time
import pytest
from host_spec_helpers import (
    MockClient,
    MockWaitResult,
    ScriptedBridgeClient,
    _state_with_decision,
)
from handler_suite_helpers import (
    _menu_state,
    client,
    ctx,
)
from handler_suite_helpers import ECHO_TERMINAL_ROWS, _passive_terminal_screen


# ---------------------------------------------------------------------------
# Transactional act — regressions and recorded live fixtures
# ---------------------------------------------------------------------------


# Verbatim from a recorded agent event log (line 106): the follow-up wait
# that proved act("LOG") had in fact succeeded.
_TIMEOUT_LOG_SCREEN_STORY = [
    {"type": "narration", "text": "EVIDENCE LOG"},
    {"type": "narration", "text": (
        "• Specialization: signal processing — expertise in decoding "
        "and tracing transmissions")},
    {"type": "narration", "text": (
        "• Anomalous signal decoded — message addressed to Elara by "
        "name, claims temporal origin")},
]

# Verbatim from a second recorded event log (line 90): the 500-char
# `game` payload the bridge emitted 51 ms before the recovery wait
# returned, and which the recovery wait did not contain.
_RECOVERY_DROPPED_STORY = [
    {"type": "narration", "text": (
        "Two questions. I had a hundred, and the machine on the other end of "
        "seven years gave me two.")},
    {"type": "narration", "text": (
        "The next day, Elara is taking a lunch break in the canteen.")},
    {"type": "dialogue", "character": "Dr. Chen",
     "text": "Elara! Elara, you won't believe this!"},
    {"type": "dialogue", "character": "Dr. Voss", "text": "What is it?"},
]

# The nav screen both of that run's recovery waits DID return (line 93 / line 198).
_RECOVERY_NAV_PENDING = {
    "type": "choice_request",
    "id": "observatory_map",
    "choices": ["KIT", "LOG"],
}


class TestTransactionalActRegressions:
    """Each test is one execution probe of the transaction contract."""

    # -- The transaction view must not clobber formatted output ----------

    def test_wait_keeps_the_rendered_choice_list_beside_the_transaction(self, ctx):
        """`out.update(transaction)` replaced the rendered choice block with a bool."""
        from vnflight.handlers import handle_wait

        ctx.client._wait_result = MockWaitResult(
            events=[{"type": "narration", "text": "The corridor is dark."}],
            pending={
                "type": "choice_request", "id": "fork",
                "choices": ["Go left", "Go right"],
            },
            transaction={
                "action_nonce": "tx-1", "action_id": 12,
                "transaction_state": "settled", "pending": False,
                "ok": True, "success": True,
                "settled_pending": {"id": "fork"},
                "settled_screen": {"buttons": []},
            },
        )

        result = handle_wait(ctx, {"timeout": 5, "action_nonce": "tx-1"})

        # The formatter still owns `pending`: it is the rendered block.
        assert isinstance(result["pending"], str)
        assert "Go left" in result["pending"]
        assert "Go right" in result["pending"]
        # Transaction metadata is additive and namespaced.
        assert result["transaction"]["transaction_state"] == "settled"
        assert result["transaction_state"] == "settled"
        assert result["action_id"] == 12
        assert result["transaction_pending"] is False
        # Raw settle snapshots are diagnostics, not agent-facing payload.
        assert "settled_pending" not in result
        assert "settled_screen" not in result
        assert "settled_pending" not in result["transaction"]

    def test_transaction_does_not_overwrite_the_wait_stream_closed_flag(self, ctx):
        from vnflight.handlers import handle_wait

        ctx.client._wait_result = MockWaitResult(
            events=[{"type": "narration", "text": "Fin."}],
            stream_closed=False,
            transaction={
                "action_nonce": "tx-2", "action_id": 3,
                "transaction_state": "settled", "pending": False,
                "ended": True,
            },
        )

        result = handle_wait(ctx, {"timeout": 5, "action_nonce": "tx-2"})

        assert result.get("stream_closed") in (None, False)
        assert result.get("ended") in (None, False)
        assert result["transaction"]["ended"] is True


    # -- The resolution probe's GET timeout is the remaining budget ---------

    def test_probe_survives_a_slow_bridge_within_its_budget(self, simulated_host_time):
        """A 0.5 s GET inside a 2 s probe budget must succeed.

        The read timeout used to be capped at _ACT_APPLY_PROBE_POLL_SECONDS
        (0.1 s), which made the deadline term dead code: every probe request
        was a 100 ms one, so under any real bridge latency the peek always
        timed out and settle routing silently fell back to prediction.
        """
        from vnflight.handlers import _probe_act_resolution, HandlerContext

        class SlowBridgeClient(MockClient):
            def __init__(self):
                super().__init__()
                self.timeouts = []

            def action_transaction(self, action_nonce, *, timeout=3.0):
                self.timeouts.append(timeout)
                if timeout < 0.5:
                    return None  # the GET would have expired first
                simulated_host_time.sleep(0.5)
                return {
                    "action_nonce": action_nonce, "action_id": 4,
                    "transaction_state": "applied", "pending": True,
                    "resolved_as": "choice", "label": "Go left",
                }

        client = SlowBridgeClient()
        ctx = HandlerContext(client=client)
        result = {"action_nonce": "slow-bridge", "ok": True}

        probed = _probe_act_resolution(ctx, result, timeout=2.0)

        assert probed["transaction_state"] == "applied"
        assert probed["resolved_as"] == "choice"
        assert probed["label"] == "Go left"
        assert client.timeouts[0] > 1.5

    # -- Live fixture 1: lines 92-106, false timeout on success -----------

    def test_false_timeout_on_a_succeeded_act(self, simulated_story_time):
        """act("LOG") reported a timeout for an action that had landed.

        Recorded event log, lines 92-106.
        The agent received
        {"ok": false, "error": "Timed out waiting for act result",
         "message": "Command 'act' submitted."}
        and a following wait showed the LOG screen open.  Under the transaction
        contract the submission cannot fail that way: it acknowledges, and the
        settle carries the screen the agent had to go fishing for.
        """
        from vnflight.handlers import HandlerContext, handle_act

        class TimeoutOnSuccessClient(MockClient):
            def act_transaction(self, target, *, action_nonce=None,
                                accept_timeout=15.0, deadline=None,
                                invocation=None, expected_snapshot=None, expected_interaction=None, expected_decision=None, expected_epoch=None):
                self.calls.append(("act_transaction", target))
                return {
                    "ok": True, "success": True,
                    "action_nonce": "terra-log", "action_id": 9,
                    "transaction_state": "accepted", "pending": True,
                    "submitted_target": target,
                }

            def action_transaction(self, action_nonce, *, timeout=3.0):
                self.calls.append(("action_transaction", action_nonce))
                return {
                    "action_nonce": "terra-log", "action_id": 9,
                    "transaction_state": "applied", "pending": True,
                    "resolved_as": "button", "label": "LOG",
                    "interaction_type": "info", "screen": "observatory_map",
                }

        client = TimeoutOnSuccessClient()
        # Pre-act: the navigation map (KIT / LOG).  Post-act: the LOG screen
        # with its single Close button — the state the follow-up wait revealed.
        map_state = {
            "status": "running",
            "game_state": {
                "interactions": [
                    {"type": "info", "source": "button", "index": 2,
                     "display_label": "LOG", "disabled": False},
                ],
            },
        }
        log_state = {
            "status": "running",
            "game_state": {
                "interactions": [
                    {"type": "nav", "source": "button", "index": 1,
                     "display_label": "Close", "disabled": False},
                ],
            },
        }
        states = [map_state, map_state]

        def stateful():
            client.calls.append(("state", {}))
            return _state_with_decision(states.pop(0) if states else log_state)

        client.state = stateful
        ctx = HandlerContext(client=client)

        result = handle_act(ctx, {"target": "LOG", "wait": True})

        # No false failure: the submission cannot report a timeout any more.
        assert "Timed out waiting for act result" not in str(result.get("error", ""))
        assert result.get("error") is None
        assert result.get("transaction_state") in {"applied", "settled"}
        assert result.get("action_nonce") == "terra-log"
        assert result.get("action_id") == 9
        # The shim's resolution is carried by the transaction, not inferred.
        assert result["resolved_as"] == "button"
        assert result["label"] == "LOG"
        # No double-act: exactly one submission.
        assert len(
            [call for call in client.calls if call[0] == "act_transaction"]) == 1
        # The follow-up observation the agent had to make by hand is part of
        # the same call now, rather than a second round trip after a failure.
        assert "wait" in result

    # -- Live fixture 2: lines 81-93, lost dialogue on recovery -----------

    def test_recovery_wait_returns_the_story_not_just_the_nav_screen(
        self, ctx,
    ):
        """The bridge emitted 500 chars of story; the client received 0.

        Recorded event log, lines 81-93.
        The MCP transport gave up at 120s (line 84); the bridge resolved act(1)
        and pushed the story at 21:43:38.288 (lines 88-90); the recovery
        wait returned a 324-char nav screen with no story text (line 93).
        The action-scoped drain is what makes that story recoverable.
        """
        from vnflight.handlers import handle_wait

        ctx.client._wait_result = MockWaitResult(
            events=list(_RECOVERY_DROPPED_STORY),
            pending=dict(_RECOVERY_NAV_PENDING),
            transaction={
                "action_nonce": "recovery-1", "action_id": 4,
                "transaction_state": "settled", "pending": False,
                "ok": True, "success": True,
                "resolved_as": "button",
                "label": "What is coming? Tell me everything.",
            },
        )

        result = handle_wait(ctx, {"action_nonce": "recovery-1", "timeout": 60})

        # The scoped drain was requested by nonce.
        assert any(
            call[0] == "wait" and call[1].get("action_nonce") == "recovery-1"
            for call in ctx.client.calls
        )
        # The dropped story is present ...
        assert "Two questions." in result["text"]
        assert "you won't believe this!" in result["text"]
        # ... AND the nav screen the old recovery wait returned alone.
        assert "KIT" in result["pending"]
        assert "LOG" in result["pending"]
        assert result["transaction_state"] == "settled"

    # -- Live fixture 3: lines 77-100, infer-from-second-trip -------------

    def test_fast_path_returns_a_nonce_bearing_acknowledgment(self):
        """act(wait=False) must hand back identity, not "command submitted".

        Recorded event log, lines 77-100.
        act(2) timed out at the transport; the agent moved on and issued
        act("GENERATOR Power Systems", wait=false), whose result (line 93) was
        a bare command_result the client had to interpret.  The original act
        finally resolved at line 96, 22s after the agent had moved on.
        """
        from vnflight.handlers import HandlerContext, handle_act

        client = MockClient()
        client._state = {
            "status": "running",
            "game_state": {
                "interactions": [
                    {"type": "nav", "source": "button", "index": 1,
                     "display_label": "GENERATOR Power Systems",
                     "disabled": False},
                ],
            },
        }
        client._act_result = {"ok": True, "resolved_as": "button"}
        ctx = HandlerContext(client=client)

        result = handle_act(
            ctx, {"target": "GENERATOR Power Systems", "wait": False})

        assert result["transaction_state"] == "accepted"
        assert result["action_nonce"]
        assert result["action_id"]
        assert result["pending"] is True
        assert result.get("error") is None
        # wait=False must not spend the resolution probe.
        assert not [
            call for call in client.calls if call[0] == "action_transaction"]

    def test_act_wait_false_then_act_again_is_not_blocked(self):
        """The act(wait=false)-then-act probe, end to end.

        The first act is never polled for, so nothing settles it client-side;
        the second act must still be submitted.
        """
        from vnflight.handlers import HandlerContext, handle_act

        client = MockClient()
        client._state = _menu_state("Go left", "Go right")
        ctx = HandlerContext(client=client)

        first = handle_act(ctx, {"target": "1", "wait": False})
        second = handle_act(ctx, {"target": "2", "wait": False})

        assert first["action_nonce"] != second["action_nonce"]
        assert second["transaction_state"] == "accepted"
        assert len(
            [call for call in client.calls if call[0] == "act_transaction"]) == 2


class TestScriptedBridgeClientContract:
    """Pin the scripted transport against BridgeClient.poll()'s contract.

    The helper's whole value is that the poll it drives is the production
    poll.  These tests keep the SCRIPT honest — the transcript/``since``
    contract, and the observable state a fence test reads back.
    """

    def test_state_read_serves_only_rows_after_the_cursor(self):
        client = ScriptedBridgeClient()
        client.push_events(
            {"type": "narration", "text": "one", "_seq": 10},
            {"type": "narration", "text": "two", "_seq": 20},
        )

        assert [e["_seq"] for e in client.poll(timeout=0)] == [10, 20]
        assert client.cursor == 20
        # A cursor that has passed a row cannot see it again.
        assert client.poll(timeout=0) == []
        client.push_events({"type": "narration", "text": "three", "_seq": 30})
        assert [e["_seq"] for e in client.poll(timeout=0)] == [30]

    def test_empty_successful_read_advances_only_the_poll_serial(self):
        client = ScriptedBridgeClient()
        client.push_events({"type": "narration", "text": "one", "_seq": 10})
        client.poll(timeout=0)
        serial, cursor = client._state_poll_serial, client.cursor

        assert client.poll(timeout=0) == []

        assert client._state_poll_serial == serial + 1
        assert client.cursor == cursor

    def test_failed_read_does_not_advance_the_poll_serial(self):
        client = ScriptedBridgeClient()
        client.script_status_code = 503

        assert client.poll(timeout=0) == []
        assert client._state_poll_serial == 0

    def test_ordinary_fence_retains_suffix_and_flags_the_boundary(self):
        client = ScriptedBridgeClient()
        client.push_events(
            {"type": "dialogue", "text": "mine", "action_id": 11, "_seq": 40},
            {"type": "dialogue", "text": "theirs",
             "action_id": 22, "_seq": 41},
            {"type": "narration", "text": "after", "_seq": 42},
        )

        events = client.poll(timeout=0, ordinary_action_id=11)

        assert [e["text"] for e in events] == ["mine"]
        assert [e["text"] for e in client._prefetched_events] == [
            "theirs", "after",
        ]
        assert client._last_poll_foreign_action_boundary is True
        assert client.cursor == 42
        assert (11, 40) in client._delivered_action_events

    def test_retained_prefetch_fences_a_fresh_state_read(self):
        client = ScriptedBridgeClient()
        client.push_events({
            "type": "dialogue", "text": "theirs",
            "action_id": 22, "_seq": 41,
        })
        assert client.poll(timeout=0, ordinary_action_id=11) == []
        reads = client.state_reads()

        client.push_events({"type": "narration", "text": "later", "_seq": 50})

        assert client.poll(timeout=0, ordinary_action_id=11) == []
        # The retained row is an ordering fence, not merely a filter: the
        # later durable row must not be read past it.
        assert client.state_reads() == reads

    def test_include_prefetched_false_skips_the_stash(self):
        client = ScriptedBridgeClient()
        client.push_events({
            "type": "dialogue", "text": "theirs",
            "action_id": 22, "_seq": 41,
        })
        assert client.poll(timeout=0, ordinary_action_id=11) == []
        # One read: the retention IS the ordering fence, so the /state loop
        # returns instead of retrying past the parked foreign row.
        serial = client._state_poll_serial
        assert serial == 1

        assert client.poll(timeout=0, include_prefetched=False) == []
        assert [e["text"] for e in client._prefetched_events] == ["theirs"]
        assert client._state_poll_serial == serial + 1


class _BlockingWaitClient(MockClient):
    """A client whose wait() holds the presentation lane until released.

    ``honor_interrupt`` mirrors BridgeClient.wait's contract: a truthy
    ``on_events`` return (idle tick included) ends the wait early. Setting it
    False models the wedged case a lifecycle preemption must survive - a wait
    that never notices the interrupt at all.
    """

    def __init__(self, honor_interrupt: bool = True):
        super().__init__()
        import threading
        self.honor_interrupt = honor_interrupt
        self.wait_entered = threading.Event()
        self.release = threading.Event()
        self.interrupted = False

    def wait(self, timeout=60, **kw):
        import time as _time
        self.calls.append(("wait", {"timeout": timeout, **kw}))
        on_events = kw.get("on_events")
        self.wait_entered.set()
        deadline = _time.monotonic() + 10.0
        while _time.monotonic() < deadline:
            if self.release.wait(0.02):
                break
            if (
                self.honor_interrupt
                and on_events is not None
                and on_events([])
            ):
                self.interrupted = True
                break
        return self._wait_result


class TestPassiveOverlayText:
    def test_overlapping_tool_cannot_release_fence_before_owner_completes(
        self, monkeypatch,
    ):
        """A later start is not a later presentation until the owner exits.

        Sequence test: every poll-serial advance below is a real
        ``BridgeClient.poll()`` against a scripted bridge, so the overlapping
        call's escape attempt uses the same signal a live overlapping call
        would have.
        """
        from vnflight import presentation_lane
        import threading
        from vnflight import handlers

        client = ScriptedBridgeClient()
        client.push_events({
            "type": "narration",
            "text": "The array hums.",
            "_seq": 120,
        })
        assert [event["_seq"] for event in client.poll(timeout=0)] == [120]
        assert client.cursor == 120
        ctx = handlers.HandlerContext(client=client)
        owner_fenced = threading.Event()
        owner_may_return = threading.Event()
        overlapping_ready = threading.Event()
        owner_result = []
        overlapping_result = []
        screen = {
            "_seq": 140,
            "_source_id": "game-a",
            "_source_seq": 140,
            "overlay_texts": ["Secondary array: ONLINE"],
            "overlay_texts_by_screen": {
                "terminal": ["Secondary array: ONLINE"],
            },
            "overlay_screens": ["terminal"],
            "overlay_generations": {"terminal": "1"},
            "passive_overlay_row_seqs": [140],
            "passive_overlay_row_seqs_by_screen": {"terminal": [140]},
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": ["Secondary array: ONLINE"],
        }

        def owner(call_ctx, _params):
            output = {}
            handlers._merge_passive_overlay_text(call_ctx, output, screen)
            owner_fenced.set()
            assert owner_may_return.wait(2.0)
            return {
                "text": "earlier narration",
                "_story_render_sections": [{
                    "channel": "text",
                    "text": "earlier narration",
                    "occurrence_ids": ["narration-130"],
                    "_bridge_seq": 130,
                }],
            }

        def overlapping(call_ctx, _params):
            assert owner_fenced.wait(2.0)
            assert client.poll(timeout=0) == []
            output = {}
            handlers._merge_passive_overlay_text(
                call_ctx, output, screen=None, sample_live=False)
            overlapping_ready.set()
            return {
                "text": "later narration",
                "_story_render_sections": [{
                    "channel": "text",
                    "text": "later narration",
                    "occurrence_ids": ["narration-150"],
                    "_bridge_seq": 150,
                }],
            }

        def later(call_ctx, _params):
            output = {}
            handlers._merge_passive_overlay_text(
                call_ctx, output, screen=None, sample_live=False)
            return output

        monkeypatch.setitem(handlers._HANDLERS, "_test_owner", owner)
        monkeypatch.setitem(
            handlers._HANDLERS, "_test_overlapping", overlapping)
        monkeypatch.setitem(handlers._HANDLERS, "_test_later", later)
        monkeypatch.setattr(
            presentation_lane,
            "_PRESENTATION_RESULT_TOOLS",
            presentation_lane._PRESENTATION_RESULT_TOOLS | {
                "_test_owner", "_test_overlapping", "_test_later",
            },
        )
        monkeypatch.setattr(
            presentation_lane,
            "_OVERLAY_PRESENTATION_RESULT_TOOLS",
            presentation_lane._OVERLAY_PRESENTATION_RESULT_TOOLS | {
                "_test_owner", "_test_overlapping", "_test_later",
            },
        )

        thread = threading.Thread(target=lambda: owner_result.append(
            handlers.handle_tool(ctx, "_test_owner", {})))
        thread.start()
        assert owner_fenced.wait(2.0)

        concurrent_thread = threading.Thread(target=lambda: (
            overlapping_result.append(
                handlers.handle_tool(ctx, "_test_overlapping", {}))
        ))
        concurrent_thread.start()
        assert not overlapping_ready.wait(0.1)
        concurrent_thread.join(2.0)
        assert not concurrent_thread.is_alive()
        assert overlapping_result[0]["reason"] == (
            "presentation_call_in_flight")
        assert ctx._presentation_call_lock.locked()
        owner_may_return.set()
        thread.join(2.0)
        assert not thread.is_alive()
        assert not ctx._presentation_call_lock.locked()
        assert handlers.render_tool_result_text(owner_result[0]) == (
            "earlier narration"
        )

        assert client.poll(timeout=0) == []
        recovered = handlers.handle_tool(ctx, "_test_later", {})
        assert handlers.render_tool_result_text(recovered) == (
            "Secondary array: ONLINE")

    @pytest.mark.parametrize("cursor_catches_up", [False, True])
    def test_overlay_cannot_overtake_an_inflight_intermediate_call(
        self, monkeypatch, cursor_catches_up,
    ):
        from vnflight import presentation_lane
        import threading
        from vnflight import handlers

        client = ScriptedBridgeClient()
        client.push_events({
            "type": "narration",
            "text": "older narration",
            "_seq": 120,
        })
        assert [event["_seq"] for event in client.poll(timeout=0)] == [120]
        assert client.cursor == 120
        ctx = handlers.HandlerContext(client=client)
        owner_fenced = threading.Event()
        owner_may_return = threading.Event()
        poller_started = threading.Event()
        poller_may_return = threading.Event()
        poller_result = []
        release_ready = threading.Event()
        release_result = []
        screen = {
            "_seq": 140,
            "_source_id": "game-a",
            "_source_seq": 140,
            "overlay_texts": ["Ambient temperature: -38C"],
            "overlay_texts_by_screen": {
                "terminal": ["Ambient temperature: -38C"],
            },
            "overlay_screens": ["terminal"],
            "overlay_generations": {"terminal": "1"},
            "passive_overlay_row_seqs": [140],
            "passive_overlay_row_seqs_by_screen": {"terminal": [140]},
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": ["Ambient temperature: -38C"],
        }

        def owner(call_ctx, _params):
            output = {}
            handlers._merge_passive_overlay_text(call_ctx, output, screen)
            owner_fenced.set()
            assert owner_may_return.wait(2.0)
            return output

        def poller(_call_ctx, _params):
            if cursor_catches_up:
                # The panel's durable row lands: a real poll carries the
                # ordinary cursor across the fenced sequence.
                client.push_events({**screen, "type": "screen_content"})
                assert [
                    event["_seq"] for event in client.poll(timeout=0)
                ] == [140]
                assert client.cursor == 140
                ctx.overlay.timeline_source_sequences["game-a"] = 140
            else:
                # A successful but empty /state read: the serial advances,
                # the cursor does not.
                assert client.poll(timeout=0) == []
                assert client.cursor == 120
            poller_started.set()
            assert poller_may_return.wait(2.0)
            return {"text": "older narration"}

        def release(call_ctx, _params):
            output = {}
            handlers._merge_passive_overlay_text(
                call_ctx, output, screen=None, sample_live=False)
            release_ready.set()
            return output

        monkeypatch.setitem(handlers._HANDLERS, "_test_owner_gap", owner)
        monkeypatch.setitem(handlers._HANDLERS, "_test_poller_gap", poller)
        monkeypatch.setitem(handlers._HANDLERS, "_test_release_gap", release)
        monkeypatch.setattr(
            presentation_lane,
            "_PRESENTATION_RESULT_TOOLS",
            presentation_lane._PRESENTATION_RESULT_TOOLS | {
                "_test_owner_gap", "_test_poller_gap", "_test_release_gap",
            },
        )
        monkeypatch.setattr(
            presentation_lane,
            "_OVERLAY_PRESENTATION_RESULT_TOOLS",
            presentation_lane._OVERLAY_PRESENTATION_RESULT_TOOLS | {
                "_test_owner_gap", "_test_poller_gap", "_test_release_gap",
            },
        )

        owner_thread = threading.Thread(
            target=handlers.handle_tool,
            args=(ctx, "_test_owner_gap", {}),
        )
        poller_thread = threading.Thread(
            target=lambda: poller_result.append(
                handlers.handle_tool(ctx, "_test_poller_gap", {})),
        )
        owner_thread.start()
        assert owner_fenced.wait(2.0)
        poller_thread.start()
        assert not poller_started.wait(0.1)
        poller_thread.join(2.0)
        assert not poller_thread.is_alive()
        assert poller_result[0]["reason"] == "presentation_call_in_flight"

        owner_may_return.set()
        owner_thread.join(2.0)
        assert not owner_thread.is_alive()
        poller_result.clear()
        poller_thread = threading.Thread(
            target=lambda: poller_result.append(
                handlers.handle_tool(ctx, "_test_poller_gap", {})),
        )
        poller_thread.start()
        assert poller_started.wait(2.0)
        poller_may_return.set()
        poller_thread.join(2.0)
        assert not poller_thread.is_alive()
        assert handlers.render_tool_result_text(poller_result[0]).splitlines() == [
            "older narration",
            "",
            "Ambient temperature: -38C",
        ]
        recovered = handlers.handle_tool(ctx, "_test_release_gap", {})
        assert release_ready.is_set()
        assert handlers.render_tool_result_text(recovered) == "(no new events)"

    def test_older_call_cannot_steal_later_owners_overlay(
        self, monkeypatch,
    ):
        from vnflight import presentation_lane
        import threading
        from vnflight import handlers

        client = MockClient()
        client.cursor = 120
        client._state_poll_serial = 7
        ctx = handlers.HandlerContext(client=client)
        older_started = threading.Event()
        older_may_merge = threading.Event()
        owner_fenced = threading.Event()
        owner_may_return = threading.Event()
        older_result = []
        owner_result = []
        screen = {
            "_seq": 140,
            "_source_id": "game-a",
            "_source_seq": 140,
            "overlay_texts": ["Deep field sensors: CALIBRATING..."],
            "overlay_texts_by_screen": {
                "terminal": ["Deep field sensors: CALIBRATING..."],
            },
            "overlay_screens": ["terminal"],
            "overlay_generations": {"terminal": "1"},
            "passive_overlay_row_seqs": [140],
            "passive_overlay_row_seqs_by_screen": {"terminal": [140]},
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": ["Deep field sensors: CALIBRATING..."],
        }

        def older(call_ctx, _params):
            older_started.set()
            assert older_may_merge.wait(2.0)
            output = {}
            handlers._merge_passive_overlay_text(
                call_ctx, output, screen=None, sample_live=False)
            return output

        def owner(call_ctx, _params):
            output = {}
            handlers._merge_passive_overlay_text(call_ctx, output, screen)
            client.cursor = 140
            ctx.overlay.timeline_source_sequences["game-a"] = 140
            owner_fenced.set()
            assert owner_may_return.wait(2.0)
            return output

        def release(call_ctx, _params):
            output = {}
            handlers._merge_passive_overlay_text(
                call_ctx, output, screen=None, sample_live=False)
            return output

        monkeypatch.setitem(handlers._HANDLERS, "_test_older", older)
        monkeypatch.setitem(handlers._HANDLERS, "_test_later_owner", owner)
        monkeypatch.setitem(handlers._HANDLERS, "_test_release_owner", release)
        monkeypatch.setattr(
            presentation_lane,
            "_PRESENTATION_RESULT_TOOLS",
            presentation_lane._PRESENTATION_RESULT_TOOLS | {
                "_test_older", "_test_later_owner", "_test_release_owner",
            },
        )
        monkeypatch.setattr(
            presentation_lane,
            "_OVERLAY_PRESENTATION_RESULT_TOOLS",
            presentation_lane._OVERLAY_PRESENTATION_RESULT_TOOLS | {
                "_test_older", "_test_later_owner", "_test_release_owner",
            },
        )

        older_thread = threading.Thread(target=lambda: older_result.append(
            handlers.handle_tool(ctx, "_test_older", {})))
        owner_thread = threading.Thread(target=lambda: owner_result.append(
            handlers.handle_tool(ctx, "_test_later_owner", {})))
        older_thread.start()
        assert older_started.wait(2.0)
        owner_thread.start()
        assert not owner_fenced.wait(0.1)
        owner_thread.join(2.0)
        assert not owner_thread.is_alive()
        assert owner_result[0]["reason"] == "presentation_call_in_flight"

        older_may_merge.set()
        older_thread.join(2.0)
        assert not older_thread.is_alive()
        assert handlers.render_tool_result_text(older_result[0]) == (
            "(no new events)"
        )
        owner_result.clear()
        owner_thread = threading.Thread(target=lambda: owner_result.append(
            handlers.handle_tool(ctx, "_test_later_owner", {})))
        owner_thread.start()
        assert owner_fenced.wait(2.0)

        owner_may_return.set()
        owner_thread.join(2.0)
        assert not owner_thread.is_alive()
        assert handlers.render_tool_result_text(owner_result[0]) == (
            "Deep field sensors: CALIBRATING..."
        )
        recovered = handlers.handle_tool(ctx, "_test_release_owner", {})
        assert handlers.render_tool_result_text(recovered) == "(no new events)"

    def test_concurrent_state_call_is_refused_before_its_handler_runs(
        self, monkeypatch,
    ):
        from vnflight import presentation_lane
        import threading
        import time
        from vnflight import handlers

        ctx = handlers.HandlerContext(client=MockClient())
        first_entered = threading.Event()
        first_may_return = threading.Event()
        observed = []

        def concurrent(_call_ctx, _params):
            observed.append(handlers._ACTIVE_PRESENTATION_INVOCATION.get())
            first_entered.set()
            assert first_may_return.wait(2.0)
            return {}

        monkeypatch.setitem(
            handlers._HANDLERS, "_test_simultaneous_entry", concurrent)
        monkeypatch.setattr(
            presentation_lane,
            "_PRESENTATION_RESULT_TOOLS",
            presentation_lane._PRESENTATION_RESULT_TOOLS | {
                "_test_simultaneous_entry",
            },
        )
        first = threading.Thread(
            target=handlers.handle_tool,
            args=(ctx, "_test_simultaneous_entry", {}),
        )
        first.start()
        assert first_entered.wait(2.0)

        refused = handlers.handle_tool(ctx, "state", {
            "_response_deadline": time.monotonic() + 0.05,
        })

        assert refused["reason"] == "presentation_call_in_flight"
        assert observed == [id(ctx)]
        assert ctx.client.calls == []
        first_may_return.set()
        first.join(2.0)
        assert not first.is_alive()
        assert not ctx._presentation_call_lock.locked()

    def test_busy_presentation_lane_reports_owner_age_and_watchdog(self):
        import time
        from vnflight import handlers

        ctx = handlers.HandlerContext(client=MockClient())
        ctx._presentation_call_name = "wait"
        ctx._presentation_call_started_at = time.monotonic() - 12.0
        ctx._presentation_call_watchdog_seconds = 10.0
        ctx._presentation_call_lock.acquire()
        try:
            result = handlers.handle_tool(ctx, "state", {})
        finally:
            ctx._presentation_call_lock.release()

        assert result["reason"] == "presentation_call_in_flight"
        assert result["active_tool"] == "wait"
        assert result["active_for_seconds"] >= 12.0
        assert result["watchdog_exceeded"] is True
        assert "watchdog threshold was exceeded" in result["error"]

    def test_busy_wait_watchdog_uses_expected_call_deadline(self):
        from vnflight import presentation_lane
        import time
        from vnflight import handlers

        ctx = handlers.HandlerContext(client=MockClient())
        ctx._presentation_call_name = "wait"
        ctx._presentation_call_started_at = time.monotonic() - 300.0
        ctx._presentation_call_watchdog_at = (
            ctx._presentation_call_started_at + 305.0)

        before_budget = presentation_lane._presentation_call_busy_result(ctx)
        ctx._presentation_call_watchdog_at = time.monotonic() - 0.1
        after_budget = presentation_lane._presentation_call_busy_result(ctx)

        assert before_budget["watchdog_exceeded"] is False
        assert after_budget["watchdog_exceeded"] is True

    def test_mcp_result_deadline_overrides_long_requested_wait_watchdog(self):
        from vnflight import presentation_lane
        import time
        from vnflight import handlers

        ctx = handlers.HandlerContext(client=MockClient())
        started = time.monotonic() - 116.0
        watchdog_at = presentation_lane._presentation_watchdog_at(
            ctx,
            "wait",
            {"timeout": 300, "_result_deadline": time.monotonic() + 110.0},
            started,
        )

        assert watchdog_at < time.monotonic()

    def test_presentation_lane_clears_watchdog_owner_after_return(
        self, monkeypatch,
    ):
        from vnflight import presentation_lane
        from vnflight import handlers

        ctx = handlers.HandlerContext(client=MockClient())
        monkeypatch.setitem(
            handlers._HANDLERS, "_test_watchdog_owner",
            lambda _ctx, _params: {"ok": True},
        )
        monkeypatch.setattr(
            presentation_lane,
            "_PRESENTATION_RESULT_TOOLS",
            presentation_lane._PRESENTATION_RESULT_TOOLS | {"_test_watchdog_owner"},
        )

        result = handlers.handle_tool(ctx, "_test_watchdog_owner", {})

        assert result == {"ok": True, "action_outcome": "applied"}
        assert ctx._presentation_call_name is None
        assert ctx._presentation_call_started_at == 0.0
        assert ctx._presentation_call_watchdog_at == 0.0

    def test_stop_interrupts_a_long_wait_that_holds_the_lane(self):
        import threading
        from vnflight import handlers

        client = _BlockingWaitClient()
        ctx = handlers.HandlerContext(client=client)
        ctx._presentation_preempt_wait_seconds = 5.0
        cli_calls = []
        ctx.hooks.run_cli = lambda *args, **kw: (
            cli_calls.append(args), {"ok": True, "output": "stopped"})[1]

        wait_result = []
        waiter = threading.Thread(target=lambda: wait_result.append(
            handlers.handle_tool(ctx, "wait", {"timeout": 300})))
        waiter.start()
        assert client.wait_entered.wait(2.0)

        stopped = handlers.handle_tool(ctx, "stop", {"game": "echoes"})

        assert stopped["ok"] is True
        # The owner handed the lane back, so nothing had to be fenced off.
        assert "presentation_lane_preempted" not in stopped
        assert client.interrupted is True
        assert any("stop" in args for args in cli_calls)
        waiter.join(5.0)
        assert not waiter.is_alive()
        assert "presentation_lane_superseded" not in wait_result[0]

    def test_second_wait_is_still_refused_while_a_wait_holds_the_lane(self):
        import threading
        from vnflight import handlers

        client = _BlockingWaitClient()
        ctx = handlers.HandlerContext(client=client)

        waiter = threading.Thread(
            target=handlers.handle_tool, args=(ctx, "wait", {"timeout": 300}))
        waiter.start()
        try:
            assert client.wait_entered.wait(2.0)
            refused = handlers.handle_tool(ctx, "wait", {"timeout": 5})
        finally:
            client.release.set()

        assert refused["reason"] == "presentation_call_in_flight"
        assert refused["active_tool"] == "wait"
        waiter.join(5.0)
        assert not waiter.is_alive()

    def test_stop_preempts_a_wedged_wait_and_fences_its_late_result(
        self, monkeypatch,
    ):
        from vnflight import presentation_lane
        import threading
        from vnflight import handlers

        client = _BlockingWaitClient(honor_interrupt=False)
        ctx = handlers.HandlerContext(client=client)
        # The wedged owner never notices the interrupt; keep the bounded wait
        # short so the test exercises the take-over branch quickly.
        ctx._presentation_preempt_wait_seconds = 0.2
        ctx.hooks.run_cli = lambda *args, **kw: {
            "ok": True, "output": "stopped"}
        ctx.overlay.pending_deliveries = [{
            "id": "row-9",
            "text": "Reactor: CRITICAL",
            "occurrence_ids": ["row-9"],
            "_bridge_seq": 40,
        }]
        ctx.overlay.timeline_source_sequences = {"dead-game": 40}

        flushed = []
        real_flush = presentation_lane._flush_public_presentation_rows
        monkeypatch.setattr(
            presentation_lane,
            "_flush_public_presentation_rows",
            lambda c, r, p: (flushed.append(r), real_flush(c, r, p))[1],
        )

        wait_result = []
        waiter = threading.Thread(target=lambda: wait_result.append(
            handlers.handle_tool(ctx, "wait", {"timeout": 300})))
        waiter.start()
        assert client.wait_entered.wait(2.0)

        stopped = handlers.handle_tool(ctx, "stop", {"game": "echoes"})

        assert stopped["ok"] is True
        assert stopped["presentation_lane_preempted"] is True
        assert client.interrupted is False
        # The stop cleared the dead game's ledgers even though the wedged
        # wait still owned the lane.
        assert ctx.overlay.pending_deliveries == []
        assert ctx.overlay.timeline_source_sequences == {}

        client.release.set()
        waiter.join(5.0)
        assert not waiter.is_alive()
        # The abandoned wait never reached the publication boundary, and its
        # late ledger writes were discarded rather than left for the next game.
        assert flushed == []
        assert wait_result[0]["presentation_lane_superseded"] is True
        assert ctx.overlay.pending_deliveries == []
        assert ctx.overlay.timeline_source_sequences == {}
        assert "Reactor: CRITICAL" not in handlers.render_tool_result_text(
            handlers.handle_tool(ctx, "state", {}))

    def test_preemptible_binding_transition_takes_over_a_wedged_lane(self):
        from vnflight import handlers
        import threading

        ctx = handlers.HandlerContext(client=MockClient())
        ctx._presentation_preempt_wait_seconds = 0.05
        ctx.overlay.pending_deliveries = [{"id": 1, "text": "old row"}]
        ctx._presentation_call_lock.acquire()
        # Model a known observation owner; an anonymous held lock is never
        # evidence that its holder can safely be superseded.
        ctx._presentation_call_name = 'wait'
        ctx._presentation_call_thread = threading.get_ident()
        ctx._presentation_wait_owner = (threading.get_ident(), ctx._presentation_lane_epoch, object())
        try:
            result = handlers.run_presentation_transition(
                ctx,
                lambda: {"ok": True},
                transition_name="bridge_connect",
                preemptible=True,
            )
        finally:
            ctx._presentation_call_lock.release()

        assert result["ok"] is True
        assert result["presentation_lane_preempted"] is True
        assert ctx.overlay.pending_deliveries == []

    def test_lifecycle_lane_wait_is_bounded_by_the_response_deadline(self):
        from vnflight import presentation_lane
        import time
        from vnflight import handlers

        ctx = handlers.HandlerContext(client=MockClient())
        ctx._presentation_preempt_wait_seconds = 30.0

        assert presentation_lane._presentation_preempt_budget(ctx, {}) == 30.0
        bounded = presentation_lane._presentation_preempt_budget(ctx, {
            "_response_deadline": time.monotonic() + 25.0,
        })
        assert 4.0 < bounded < 5.1
        assert presentation_lane._presentation_preempt_budget(ctx, {
            "_transport_deadline": time.monotonic() + 5.0,
        }) == 0.0

    def test_public_state_claims_deferred_overlay_story_once(
        self, monkeypatch,
    ):
        from vnflight import handlers

        ctx = handlers.HandlerContext(client=MockClient())
        ctx.overlay.pending_deliveries = [{
            "id": "row-1",
            "text": "Secondary array: ONLINE",
            "occurrence_ids": ["row-1"],
            "_bridge_seq": 12,
        }]
        monkeypatch.setitem(
            handlers._HANDLERS, "state", lambda _ctx, _params: {})

        first = handlers.handle_tool(ctx, "state", {})
        second = handlers.handle_tool(ctx, "state", {})

        assert handlers.render_tool_result_text(first) == (
            "Secondary array: ONLINE")
        assert handlers.render_tool_result_text(second) == "(no new events)"

    def test_public_state_discards_overlay_but_preserves_unproven_action(
        self, monkeypatch,
    ):
        from vnflight import handlers
        from vnflight.client import BridgeClient

        client = BridgeClient("http://127.0.0.1:18385", slot_prefix="/1", credential=scripted_credential('http://127.0.0.1:18385','/1'))
        client._track_action_nonce("old-action", 4)
        ctx = handlers.HandlerContext(client=client)
        ctx.overlay.timeline_source_sequences = {"game": 10}
        ctx.overlay.pending_deliveries = [{
            "id": "old-row",
            "text": "OLD TIMELINE ROW",
            "occurrence_ids": ["old-row"],
            "_bridge_seq": 12,
        }]
        monkeypatch.setattr(client, "state", lambda **_kwargs: {
            "status": "playing",
            "transcript": [{
                "type": "game_started",
                "_source_id": "game",
                "_source_seq": 20,
                "_seq": 20,
            }],
        })
        from vnflight import overlay_presentation
        monkeypatch.setattr(
            overlay_presentation, "_get_screen", lambda *_args, **_kwargs: None)

        result = handlers.handle_tool(ctx, "state", {})

        assert "OLD TIMELINE ROW" not in handlers.render_tool_result_text(result)
        assert ctx.overlay.pending_deliveries == []
        assert ctx.overlay.timeline_source_sequences == {"game": 20}
        # The native boundary has no monotonic action id. Its overlay is
        # certainly stale, but there is no proof that an unresolved action
        # predates it, so nonce retirement deliberately fails duplicate-side.
        assert client._active_action_nonces == ["old-action"]
        assert client._auto_action_nonce_retired == {}

    def test_public_state_preserves_action_that_owns_timeline_boundary(
        self, monkeypatch,
    ):
        from vnflight import handlers
        from vnflight.client import BridgeClient

        client = BridgeClient("http://127.0.0.1:18385", slot_prefix="/1", credential=scripted_credential('http://127.0.0.1:18385','/1'))
        client._track_action_nonce("old-action", 4)
        client._track_action_nonce("start-action", 10)
        ctx = handlers.HandlerContext(client=client)
        ctx.overlay.timeline_source_sequences = {"game": 10}
        ctx.overlay.pending_deliveries = [{
            "id": "old-row",
            "text": "OLD TIMELINE ROW",
            "occurrence_ids": ["old-row"],
            "_bridge_seq": 12,
        }]
        monkeypatch.setattr(client, "state", lambda **_kwargs: {
            "status": "playing",
            "transcript": [{
                "type": "game_started",
                "action_id": 10,
                "_source_id": "game",
                "_source_seq": 20,
                "_seq": 20,
            }],
        })
        from vnflight import overlay_presentation
        monkeypatch.setattr(
            overlay_presentation, "_get_screen", lambda *_args, **_kwargs: None)

        result = handlers.handle_tool(ctx, "state", {})

        assert "OLD TIMELINE ROW" not in handlers.render_tool_result_text(result)
        assert ctx.overlay.pending_deliveries == []
        assert client._active_action_nonces == ["start-action"]
        assert client._auto_action_nonce_retired == {
            "old-action": "timeline_reset",
        }

    def test_public_state_preserves_unknown_action_through_explicit_receipt(
        self, monkeypatch,
    ):
        from unittest.mock import patch
        from vnflight import handlers
        from vnflight.client import BridgeClient

        client = BridgeClient("http://127.0.0.1:18385", slot_prefix="/1", credential=scripted_credential('http://127.0.0.1:18385','/1'))
        client._action_delivery_reset_generation = 5
        client._track_action_nonce("lost-acceptance")
        ctx = handlers.HandlerContext(client=client)
        monkeypatch.setattr(client, "state", lambda **_kwargs: {
            "status": "playing",
            "reset_generation": 5,
            "transcript": [{
                "type": "game_started",
                "action_id": 10,
                "_source_id": "game",
                "_source_seq": 20,
                "_seq": 20,
            }],
        })
        from vnflight import overlay_presentation
        monkeypatch.setattr(
            overlay_presentation, "_get_screen", lambda *_args, **_kwargs: None)

        handlers.handle_tool(ctx, "state", {})

        assert client._active_action_nonces == ["lost-acceptance"]
        assert "lost-acceptance" not in client._auto_action_nonce_retired

        transaction = {
            "action_nonce": "lost-acceptance",
            "action_id": 10,
            "reset_generation": 5,
            "transaction_state": "settled",
            "pending": False,
            "delivery_end": 99,
            "events": [{
                "type": "narration",
                "text": "The new opening continues.",
                "action_id": 10,
                "_seq": 21,
            }],
        }
        with patch.object(
            client, "_get", return_value=(200, {"transaction": transaction}),
        ):
            continued = client.wait(
                timeout=0.1,
                min_wait=0,
                action_nonce="lost-acceptance",
            )

        assert [event.get("text") for event in continued.events] == [
            "The new opening continues.",
        ]

    def test_public_state_uses_latest_retained_lifecycle_owner(
        self, monkeypatch,
    ):
        from vnflight import handlers
        from vnflight.client import BridgeClient

        client = BridgeClient("http://127.0.0.1:18385", slot_prefix="/1", credential=scripted_credential('http://127.0.0.1:18385','/1'))
        client._track_action_nonce("older-start", 10)
        client._track_action_nonce("current-load", 20)
        ctx = handlers.HandlerContext(client=client)
        monkeypatch.setattr(client, "state", lambda **_kwargs: {
            "status": "playing",
            "transcript": [{
                "type": "game_started",
                "action_id": 10,
                "_source_id": "game",
                "_source_seq": 10,
                "_seq": 10,
            }, {
                "type": "game_resumed",
                "action_id": 20,
                "_source_id": "game",
                "_source_seq": 20,
                "_seq": 20,
            }],
        })
        from vnflight import overlay_presentation
        monkeypatch.setattr(
            overlay_presentation, "_get_screen", lambda *_args, **_kwargs: None)

        handlers.handle_tool(ctx, "state", {})

        assert client._active_action_nonces == ["current-load"]
        assert client._auto_action_nonce_retired == {
            "older-start": "timeline_reset",
        }
        assert ctx.overlay.timeline_source_sequences == {"game": 20}

    def test_delayed_owned_boundary_preserves_newer_active_action(
        self, monkeypatch,
    ):
        from vnflight import handlers
        from vnflight.client import BridgeClient

        client = BridgeClient("http://127.0.0.1:18385", slot_prefix="/1", credential=scripted_credential('http://127.0.0.1:18385','/1'))
        client._track_action_nonce("start-action", 10)
        client._track_action_nonce("newer-action", 11)
        ctx = handlers.HandlerContext(client=client)
        monkeypatch.setattr(client, "state", lambda **_kwargs: {
            "status": "playing",
            "transcript": [{
                "type": "game_started",
                "action_id": 10,
                "_source_id": "game",
                "_source_seq": 20,
                "_seq": 20,
            }],
        })
        from vnflight import overlay_presentation
        monkeypatch.setattr(
            overlay_presentation, "_get_screen", lambda *_args, **_kwargs: None)

        handlers.handle_tool(ctx, "state", {})

        assert client._active_action_nonces == [
            "start-action", "newer-action",
        ]
        assert client._auto_action_nonce_retired == {}

    def test_unresolved_older_action_cannot_replay_across_state_boundary(
        self, monkeypatch,
    ):
        from unittest.mock import patch
        from vnflight import handlers
        from vnflight.client import BridgeClient

        client = BridgeClient("http://127.0.0.1:18385", slot_prefix="/1", credential=scripted_credential('http://127.0.0.1:18385','/1'))
        client._track_action_nonce("older-unknown")
        client._track_action_nonce("start-unknown")
        ctx = handlers.HandlerContext(client=client)
        boundary_state = {
            "status": "playing",
            "reset_generation": 5,
            "transcript": [{
                "type": "game_started",
                "action_id": 20,
                "_source_id": "game",
                "_source_seq": 20,
                "_seq": 20,
            }],
        }
        from vnflight import overlay_presentation
        monkeypatch.setattr(
            overlay_presentation, "_get_screen", lambda *_args, **_kwargs: None)
        with patch.object(client, "_get", return_value=(200, boundary_state)):
            handlers.handle_tool(ctx, "state", {})

        assert client._active_action_nonces == [
            "older-unknown", "start-unknown",
        ]
        # A transport retry reuses the nonce; it must not erase the boundary.
        client._track_action_nonce("older-unknown")
        old_transaction = {
            "action_nonce": "older-unknown",
            "action_id": 19,
            "reset_generation": 5,
            "transaction_state": "settled",
            "pending": False,
            "delivery_end": 99,
            "events": [{
                "type": "narration",
                "text": "OLD ENDING ROW",
                "action_id": 19,
                "_seq": 99,
            }],
        }
        with patch.object(
            client, "_get", return_value=(200, {"transaction": old_transaction}),
        ):
            waited = client.wait(
                timeout=0.1,
                min_wait=0,
                action_nonce="older-unknown",
            )

        assert waited.events == []
        assert "older-unknown" not in client._active_action_nonces
        assert client._active_action_nonces == ["start-unknown"]
        assert client._auto_action_nonce_retired["older-unknown"] == (
            "timeline_reset"
        )

    def test_overlapping_calls_claim_deferred_overlay_once(self):
        import threading
        from vnflight.handlers import HandlerContext
        from vnflight.overlay_presentation import (
            _claim_passive_overlay_deliveries,
        )

        ctx = HandlerContext(client=MockClient())
        ctx.overlay.pending_deliveries = [{
            "id": "row-1", "text": "Secondary array: ONLINE",
        }]
        start = threading.Barrier(3)
        claimed = []

        def claim():
            start.wait(timeout=2.0)
            claimed.append(_claim_passive_overlay_deliveries(ctx))

        threads = [threading.Thread(target=claim) for _ in range(2)]
        for thread in threads:
            thread.start()
        start.wait(timeout=2.0)
        for thread in threads:
            thread.join(2.0)

        assert all(not thread.is_alive() for thread in threads)
        assert sum(len(batch) for batch in claimed) == 1
        assert [row for batch in claimed for row in batch] == [{
            "id": "row-1", "text": "Secondary array: ONLINE",
        }]
        assert ctx.overlay.pending_deliveries == []

    def test_overlapping_calls_book_durable_overlay_once(self):
        import threading
        from vnflight.handlers import (
            HandlerContext,
            _merge_passive_overlay_text,
            render_tool_result_text,
        )

        ctx = HandlerContext(client=MockClient())
        screen = {
            "overlay_texts": ["Secondary array: ONLINE"],
            "overlay_texts_by_screen": {
                "terminal": ["Secondary array: ONLINE"],
            },
            "overlay_screens": ["terminal"],
            "overlay_generations": {"terminal": "1"},
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": ["Secondary array: ONLINE"],
        }
        start = threading.Barrier(3)
        outputs = []

        def merge():
            start.wait(timeout=2.0)
            output = {}
            _merge_passive_overlay_text(ctx, output, dict(screen))
            outputs.append(render_tool_result_text(output))

        threads = [threading.Thread(target=merge) for _ in range(2)]
        for thread in threads:
            thread.start()
        start.wait(timeout=2.0)
        for thread in threads:
            thread.join(2.0)

        assert all(not thread.is_alive() for thread in threads)
        assert outputs.count("Secondary array: ONLINE") == 1
        assert outputs.count("(no new events)") == 1

    def test_timeline_reset_waits_for_overlay_ledger_owner(self):
        import threading
        from vnflight.handlers import HandlerContext, _reset_timeline_context

        ctx = HandlerContext(client=MockClient())
        ctx.overlay.text_snapshot = ["old timeline"]
        started = threading.Event()
        finished = threading.Event()

        def reset():
            started.set()
            _reset_timeline_context(ctx)
            finished.set()

        with ctx.overlay.lock:
            thread = threading.Thread(target=reset)
            thread.start()
            assert started.wait(2.0)
            assert not finished.wait(0.05)

        thread.join(2.0)
        assert not thread.is_alive()
        assert finished.is_set()
        assert ctx.overlay.text_snapshot == []

    def test_one_shot_context_uses_durable_overlay_lane_only(self):
        from vnflight.handlers import (
            HandlerContext,
            _merge_passive_overlay_text,
            render_tool_result_text,
        )

        client = MockClient()
        client.cursor = 120
        ctx = HandlerContext(
            client=client, allow_live_overlay_lookahead=False)
        output = {}
        _merge_passive_overlay_text(ctx, output, {
            "_seq": 140,
            "overlay_texts": ["Ambient temperature: -38C"],
            "overlay_texts_by_screen": {
                "terminal": ["Ambient temperature: -38C"],
            },
            "overlay_screens": ["terminal"],
        })

        assert render_tool_result_text(output) == "(no new events)"
        assert ctx.overlay.pending_deliveries == []

    def test_latest_screen_after_warm_respawn_ignores_stale_cursor(self):
        """Bridge seq resets while the running shim source keeps advancing."""
        from vnflight.handlers import (
            HandlerContext,
            _merge_passive_overlay_text,
            render_tool_result_text,
        )

        client = MockClient()
        client.cursor = 200
        client._state_poll_serial = 9
        ctx = HandlerContext(client=client)
        ctx.overlay.timeline_source_sequences = {"shim-a": 100}
        screen = {
            "_seq": 20,
            "_source_id": "shim-a",
            "_source_seq": 220,
            "overlay_texts": ["SYSTEM BOOT... OK"],
            "overlay_texts_by_screen": {"terminal": ["SYSTEM BOOT... OK"]},
            "overlay_screens": ["terminal"],
            "overlay_generations": {"terminal": "1"},
            "passive_overlay_row_seqs": [20],
            "passive_overlay_row_seqs_by_screen": {"terminal": [20]},
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": ["SYSTEM BOOT... OK"],
        }

        early: dict = {}
        _merge_passive_overlay_text(ctx, early, screen)
        assert render_tool_result_text(early) == "(no new events)"

        client.cursor = 20
        client._state_poll_serial += 1
        caught_up: dict = {}
        _merge_passive_overlay_text(
            ctx, caught_up, screen=None, sample_live=False)
        assert render_tool_result_text(caught_up) == "SYSTEM BOOT... OK"

    def test_scoped_drained_overlay_bypasses_ordinary_cursor_fence(self):
        """A transaction-owned row is not latest-screen look-ahead."""
        from vnflight.handlers import (
            HandlerContext,
            _book_drained_overlay_events,
            _merge_passive_overlay_text,
            render_tool_result_text,
        )

        client = MockClient()
        client.cursor = 120
        ctx = HandlerContext(client=client)
        durable = {
            "type": "screen_content",
            "_seq": 140,
            "_source_id": "game-a",
            "_source_seq": 140,
            "action_id": 7,
            "overlay_texts": ["SYSTEM BOOT... OK"],
            "overlay_texts_by_screen": {
                "terminal": ["SYSTEM BOOT... OK"],
            },
            "overlay_screens": ["terminal"],
            "overlay_generations": {"terminal": "2"},
            "passive_overlay_row_seqs": [140],
            "passive_overlay_row_seqs_by_screen": {
                "terminal": [140],
            },
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": ["SYSTEM BOOT... OK"],
        }
        drained = MockWaitResult(
            events=[durable],
            transaction={
                "action_id": 7,
                "_source_id": "game-a",
                "_source_seq": 130,
            },
        )

        assert _book_drained_overlay_events(ctx, drained) == []
        out: dict = {}
        _merge_passive_overlay_text(
            ctx, out, screen=None, sample_live=False)

        assert render_tool_result_text(out) == "SYSTEM BOOT... OK"
        assert ctx.overlay.pending_deliveries == []

    def test_cumulative_lookahead_uses_each_rows_original_bridge_position(self):
        from vnflight.handlers import (
            HandlerContext,
            _merge_passive_overlay_text,
            _merge_newer_render,
            render_tool_result_text,
        )

        ctx = HandlerContext(client=MockClient())
        result: dict = {}
        _merge_passive_overlay_text(ctx, result, {
            "_seq": 74,
            "overlay_texts": ["SYSTEM BOOT... OK"],
            "overlay_texts_by_screen": {
                "terminal": ["SYSTEM BOOT... OK"],
            },
            "overlay_screens": ["terminal"],
            "overlay_generations": {"terminal": "1"},
            "passive_overlay_row_seqs": [74],
            "passive_overlay_row_seqs_by_screen": {"terminal": [74]},
        })
        ctx.client.cursor = 74
        _merge_passive_overlay_text(
            ctx, result, screen=None, sample_live=False)
        _merge_newer_render(result, {
            "text": "The cursor blinks.",
            "_story_render_sections": [{
                "channel": "text",
                "text": "The cursor blinks.",
                "occurrence_ids": ["bridge:113"],
                "_bridge_seq": 113,
            }],
        }, keep_story=True)
        _merge_passive_overlay_text(ctx, result, {
            # The cumulative cache was sampled after narration, but ARIA's row
            # first appeared before it in the retained bridge stream.
            "_seq": 120,
            "overlay_texts": ["SYSTEM BOOT... OK", "ARIA v4.2.1"],
            "overlay_texts_by_screen": {
                "terminal": ["SYSTEM BOOT... OK", "ARIA v4.2.1"],
            },
            "overlay_screens": ["terminal"],
            "overlay_generations": {"terminal": "1"},
            "passive_overlay_row_seqs": [74, 82],
            "passive_overlay_row_seqs_by_screen": {
                "terminal": [74, 82],
            },
        })
        ctx.client.cursor = 120
        _merge_passive_overlay_text(
            ctx, result, screen=None, sample_live=False)

        assert render_tool_result_text(result).splitlines() == [
            "SYSTEM BOOT... OK",
            "ARIA v4.2.1",
            "",
            "The cursor blinks.",
        ]

    def test_cumulative_lookahead_dates_repeated_append_as_new_occurrence(self):
        from vnflight.handlers import HandlerContext
        from vnflight.overlay_presentation import (
            _book_passive_overlay_snapshot)

        ctx = HandlerContext(client=MockClient())
        first = _book_passive_overlay_snapshot(ctx, {
            "_seq": 10,
            "overlay_texts": ["SAME"],
            "passive_overlay_row_seqs": [10],
        })
        second = _book_passive_overlay_snapshot(ctx, {
            "_seq": 20,
            "overlay_texts": ["SAME", "SAME"],
            "passive_overlay_row_seqs": [10, 20],
        })

        assert [row["_bridge_seq"] for row in first + second] == [10, 20]

    def test_opening_rows_survive_repeated_promotions_in_source_order(self):
        """Regression: Start used to append boot rows after narration."""
        from vnflight.handlers import (
            _merge_newer_render,
            render_tool_result_text,
        )

        result = {
            "screen_text": "SYSTEM BOOT... OK\nARIA v4.2.1",
            "_overlay_deliveries": [
                {"id": 1, "text": "SYSTEM BOOT... OK",
                 "channel": "screen_text", "_bridge_seq": 74},
                {"id": 2, "text": "ARIA v4.2.1",
                 "channel": "screen_text", "_bridge_seq": 81},
            ],
        }
        _merge_newer_render(result, {
            "text": "The cursor blinks.",
            "_story_render_sections": [{
                "channel": "text",
                "text": "The cursor blinks.",
                "occurrence_ids": ["bridge:114"],
                "_bridge_seq": 114,
            }],
        }, keep_story=True)
        _merge_newer_render(result, {
            "text": "Another night.",
            "_story_render_sections": [{
                "channel": "text",
                "text": "Another night.",
                "occurrence_ids": ["bridge:120"],
                "_bridge_seq": 120,
            }],
        }, keep_story=True)

        assert render_tool_result_text(result).splitlines() == [
            "SYSTEM BOOT... OK",
            "ARIA v4.2.1",
            "",
            "The cursor blinks.",
            "Another night.",
        ]

    def test_provisional_reconciliation_keeps_a_second_equal_occurrence(self):
        from types import SimpleNamespace
        from vnflight.handlers import (
            HandlerContext,
            _book_drained_overlay_events,
            _merge_passive_overlay_text,
        )

        ctx = HandlerContext(client=MockClient())
        screen = {
            "_seq": 20,
            "overlay_texts": ["SAME"],
            "overlay_texts_by_screen": {"terminal": ["SAME"]},
            "passive_overlay_row_seqs_by_screen": {"terminal": [20]},
            "overlay_screens": ["terminal"],
            "overlay_generations": {"terminal": "1"},
        }
        _merge_passive_overlay_text(ctx, {}, screen)
        durable = {
            **screen,
            "type": "screen_content",
            "_seq": 30,
            "_source_id": "shim-a",
            "_source_seq": 30,
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": ["SAME"],
            "overlay_texts": ["SAME", "SAME"],
            "overlay_texts_by_screen": {"terminal": ["SAME", "SAME"]},
            "passive_overlay_row_seqs_by_screen": {"terminal": [20, 30]},
        }
        drained = SimpleNamespace(events=[
            durable,
            {"type": "narration", "text": "After.", "_seq": 31},
        ])

        deliveries = _book_drained_overlay_events(ctx, drained)

        assert [record["text"] for record in deliveries] == ["SAME"]
        assert [event.get("texts") for event in drained.events[:-1]] == [["SAME"]]

    def test_promoted_durable_rows_reorder_by_bridge_sequence(self):
        from vnflight.handlers import (
            _merge_newer_render,
            render_tool_result_text)

        result = {
            "screen_text": "LATER TERMINAL",
            "_overlay_deliveries": [{
                "id": -300001,
                "text": "LATER TERMINAL",
                "channel": "screen_text",
                "_bridge_seq": 30,
            }],
        }
        wait_result = {
            "text": "MIDDLE NARRATION",
            "_story_render_sections": [{
                "channel": "text",
                "text": "MIDDLE NARRATION",
                "_bridge_seq": 20,
            }],
        }

        _merge_newer_render(result, wait_result, keep_story=True)

        assert render_tool_result_text(result).splitlines() == [
            "MIDDLE NARRATION",
            "",
            "LATER TERMINAL",
        ]

    def test_promoted_overlay_inserts_among_story_with_unsequenced_prefix(self):
        from vnflight.handlers import (
            _merge_newer_render,
            render_tool_result_text,
        )

        result = {
            "text": "Selected analysis.\nBefore terminal.\nAfter terminal.",
            "screen_text": "IT IS FROM WHEN.",
            "_overlay_deliveries": [{
                "id": -4500001,
                "text": "IT IS FROM WHEN.",
                "channel": "screen_text",
                "_bridge_seq": 450,
            }],
            "_story_render_sections": [
                {"channel": "text", "text": "Selected analysis."},
                {
                    "channel": "text",
                    "text": "Before terminal.",
                    "_bridge_seq": 400,
                },
                {
                    "channel": "text",
                    "text": "After terminal.",
                    "_bridge_seq": 500,
                },
            ],
        }
        wait_result = {
            "pending": "--- CHOICE REQUIRED ---",
        }

        _merge_newer_render(result, wait_result, keep_story=True)

        assert render_tool_result_text(result).splitlines() == [
            "Selected analysis.",
            "Before terminal.",
            "",
            "IT IS FROM WHEN.",
            "",
            "After terminal.",
            "",
            "--- CHOICE REQUIRED ---",
        ]

    def test_drained_contributor_reopen_uses_screen_instance_generation(self):
        from types import SimpleNamespace
        from vnflight.handlers import (
            HandlerContext, _book_drained_overlay_events)

        ctx = HandlerContext(client=MockClient())
        full = {
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_texts": ["A", "B"],
            "overlay_texts_by_screen": {"a": ["A"], "b": ["B"]},
            "overlay_screens": ["a", "b"],
            "overlay_generations": {"a": "instance:1", "b": "instance:1"},
        }
        only_a = {
            **full,
            "overlay_texts": ["A"],
            "overlay_texts_by_screen": {"a": ["A"]},
            "overlay_screens": ["a"],
            "overlay_generations": {"a": "instance:1"},
        }
        reopened = {
            **full,
            "overlay_generations": {"a": "instance:1", "b": "instance:2"},
        }
        result = SimpleNamespace(events=[
            {"type": "narration", "text": "before"},
            full, only_a, reopened,
        ])

        deliveries = _book_drained_overlay_events(ctx, result)

        assert [record["text"] for record in deliveries] == ["A", "B", "B"]

    def test_retained_empty_same_generation_does_not_replay(self):
        from vnflight.handlers import HandlerContext, _merge_passive_overlay_text

        ctx = HandlerContext(client=MockClient())
        shown = {
            "overlay_texts": ["SAME"],
            "overlay_texts_by_screen": {"a": ["SAME"]},
            "overlay_screens": ["a"],
            "overlay_generations": {"a": "1"},
            "overlay_retained_screens": ["a"],
        }
        empty = {
            **shown,
            "overlay_texts": [],
            "overlay_texts_by_screen": {"a": []},
        }
        _merge_passive_overlay_text(ctx, {}, shown)
        _merge_passive_overlay_text(ctx, {}, empty)
        reopened: dict = {}
        _merge_passive_overlay_text(ctx, reopened, shown)

        assert "screen_text" not in reopened

        next_empty = {
            **empty,
            "overlay_generations": {"a": "2"},
        }
        _merge_passive_overlay_text(ctx, {}, next_empty)
        next_shown = {
            **shown,
            "overlay_generations": {"a": "2"},
        }
        next_output: dict = {}
        _merge_passive_overlay_text(ctx, next_output, next_shown)
        assert next_output["screen_text"] == "SAME"

    def test_retained_to_ordinary_empty_closes_generation(self):
        from vnflight.handlers import HandlerContext, _merge_passive_overlay_text

        ctx = HandlerContext(client=MockClient())
        retained = {
            "overlay_texts": ["SAME"],
            "overlay_texts_by_screen": {"a": ["SAME"]},
            "overlay_screens": ["a"],
            "overlay_generations": {"a": "instance:1"},
            "overlay_retained_screens": ["a"],
        }
        ordinary_empty = {
            **retained,
            "overlay_texts": [],
            "overlay_texts_by_screen": {"a": []},
            "overlay_retained_screens": [],
        }
        ordinary_shown = {
            **retained,
            "overlay_retained_screens": [],
        }
        _merge_passive_overlay_text(ctx, {}, retained)
        _merge_passive_overlay_text(ctx, {}, ordinary_empty)
        reopened: dict = {}
        _merge_passive_overlay_text(ctx, reopened, ordinary_shown)

        assert reopened["screen_text"] == "SAME"

    def test_game_resumed_resets_passive_overlay_ledger(self):
        from types import SimpleNamespace
        from vnflight.handlers import (
            HandlerContext,
            _book_drained_overlay_events,
            _merge_passive_overlay_text,
        )

        ctx = HandlerContext(client=MockClient())
        shown = {
            "overlay_texts": ["SAME"],
            "overlay_texts_by_screen": {"a": ["SAME"]},
            "overlay_screens": ["a"],
            "overlay_generations": {"a": "instance:1"},
        }
        _merge_passive_overlay_text(ctx, {}, shown)
        resumed = SimpleNamespace(events=[{
            "type": "game_resumed", "reason": "rollback"}])
        _book_drained_overlay_events(ctx, resumed)
        output: dict = {}
        _merge_passive_overlay_text(ctx, output, shown)

        assert output["screen_text"] == "SAME"

    def test_contributor_confirmation_books_rows_found_during_rescrape(self):
        from vnflight.handlers import HandlerContext, _merge_passive_overlay_text

        ctx = HandlerContext(client=MockClient())
        full = {
            "overlay_texts": ["A", "B"],
            "overlay_texts_by_screen": {"a": ["A"], "b": ["B"]},
            "overlay_screens": ["a", "b"],
        }
        only_a = {
            "overlay_texts": ["A"],
            "overlay_texts_by_screen": {"a": ["A"]},
            "overlay_screens": ["a"],
        }
        confirmed = {
            "overlay_texts": ["A", "B", "B2"],
            "overlay_texts_by_screen": {"a": ["A"], "b": ["B", "B2"]},
            "overlay_screens": ["a", "b"],
        }
        _merge_passive_overlay_text(ctx, {}, full)
        ctx.client._screen = confirmed
        output: dict = {}
        _merge_passive_overlay_text(ctx, output, only_a)

        assert output["screen_text"] == "B2"

    def test_confirmation_rescrape_does_not_leapfrog_prefetched_story(self):
        from vnflight.handlers import (
            HandlerContext,
            _merge_passive_overlay_text,
            render_tool_result_text,
        )

        client = MockClient()
        ctx = HandlerContext(client=client)
        full = {
            "overlay_texts": ["A", "B"],
            "overlay_texts_by_screen": {"a": ["A"], "b": ["B"]},
            "overlay_screens": ["a", "b"],
        }
        only_a = {
            "overlay_texts": ["A"],
            "overlay_texts_by_screen": {"a": ["A"]},
            "overlay_screens": ["a"],
        }
        confirmed = {
            "_seq": 140,
            "_source_id": "game-a",
            "_source_seq": 140,
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": ["B2"],
            "overlay_texts": ["A", "B", "B2"],
            "overlay_texts_by_screen": {"a": ["A"], "b": ["B", "B2"]},
            "overlay_screens": ["a", "b"],
        }
        _merge_passive_overlay_text(ctx, {}, full)
        client.cursor = 200
        client._state_poll_serial = 3
        client._prefetched_events = [{
            "type": "narration",
            "text": "Earlier narration.",
            "_seq": 130,
        }]
        client._screen = confirmed

        early: dict = {}
        _merge_passive_overlay_text(ctx, early, only_a)
        assert render_tool_result_text(early) == "(no new events)"

        client._prefetched_events = []
        ctx.overlay.timeline_source_sequences["game-a"] = 140
        recovered: dict = {}
        _merge_passive_overlay_text(
            ctx, recovered, screen=None, sample_live=False)
        assert render_tool_result_text(recovered) == "B2"

    def test_transient_missing_contributor_does_not_replay_on_return(self):
        from vnflight.handlers import HandlerContext, _merge_passive_overlay_text

        ctx = HandlerContext(client=MockClient())
        full = {
            "overlay_texts": ["A", "B"],
            "overlay_texts_by_screen": {"a": ["A"], "b": ["B"]},
            "overlay_screens": ["a", "b"],
        }
        ctx.client._screen = full
        _merge_passive_overlay_text(ctx, {}, full)
        _merge_passive_overlay_text(ctx, {}, {
            "overlay_texts": ["A"],
            "overlay_texts_by_screen": {"a": ["A"]},
            "overlay_screens": ["a"],
        })
        returned: dict = {}
        _merge_passive_overlay_text(ctx, returned, full)

        assert "screen_text" not in returned

    def test_confirmed_missing_contributor_redelivers_on_reopen(self):
        from vnflight.handlers import HandlerContext, _merge_passive_overlay_text

        ctx = HandlerContext(client=MockClient())
        full = {
            "overlay_texts": ["A", "B"],
            "overlay_texts_by_screen": {"a": ["A"], "b": ["B"]},
            "overlay_screens": ["a", "b"],
        }
        only_a = {
            "overlay_texts": ["A"],
            "overlay_texts_by_screen": {"a": ["A"]},
            "overlay_screens": ["a"],
        }
        ctx.client._screen = only_a
        _merge_passive_overlay_text(ctx, {}, full)
        _merge_passive_overlay_text(ctx, {}, only_a)
        reopened: dict = {}
        _merge_passive_overlay_text(ctx, reopened, full)

        assert reopened["screen_text"] == "B"

    def test_overlay_schema_switches_deliver_provable_appended_rows(self):
        from vnflight.handlers import HandlerContext, _merge_passive_overlay_text

        ctx = HandlerContext(client=MockClient())
        legacy = {
            "overlay_texts": ["A"],
            "overlay_screens": ["a", "b"],
        }
        modern = {
            "overlay_texts": ["A", "B"],
            "overlay_screens": ["a", "b"],
            "overlay_texts_by_screen": {"a": ["A"], "b": ["B"]},
        }
        first: dict = {}
        _merge_passive_overlay_text(ctx, first, legacy)
        assert first["screen_text"] == "A"

        switched: dict = {}
        _merge_passive_overlay_text(ctx, switched, modern)
        assert switched["screen_text"] == "B"

        downgraded: dict = {}
        _merge_passive_overlay_text(ctx, downgraded, {
            "overlay_texts": ["A", "B", "C"],
            "overlay_screens": ["a", "b"],
        })
        assert downgraded["screen_text"] == "C"

    def test_overlay_schema_switches_deliver_divergent_rows(self):
        from vnflight.handlers import HandlerContext, _merge_passive_overlay_text

        ctx = HandlerContext(client=MockClient())
        _merge_passive_overlay_text(ctx, {}, {
            "overlay_texts": ["HEADER", "OLD"],
            "overlay_screens": ["a"],
        })
        modern: dict = {}
        _merge_passive_overlay_text(ctx, modern, {
            "overlay_texts": ["HEADER", "NEW"],
            "overlay_texts_by_screen": {"a": ["HEADER", "NEW"]},
            "overlay_screens": ["a"],
        })
        assert modern["screen_text"] == "NEW"

        legacy: dict = {}
        _merge_passive_overlay_text(ctx, legacy, {
            "overlay_texts": ["HEADER", "LATEST"],
            "overlay_screens": ["a"],
        })
        assert legacy["screen_text"] == "LATEST"

    def test_absent_nonretained_contributor_reopens_independently(self):
        from vnflight.handlers import HandlerContext, _merge_passive_overlay_text

        ctx = HandlerContext(client=MockClient())
        ctx.client._screen = {}
        shown = {
            "overlay_texts": ["A retained", "B closes"],
            "overlay_texts_by_screen": {
                "a": ["A retained"], "b": ["B closes"]},
            "overlay_screens": ["a", "b"],
            "overlay_generations": {"a": "1", "b": "1"},
            "overlay_retained_screens": ["a"],
        }
        _merge_passive_overlay_text(ctx, {}, shown)
        _merge_passive_overlay_text(ctx, {}, {})

        reopened: dict = {}
        _merge_passive_overlay_text(ctx, reopened, shown)

        assert reopened["screen_text"] == "B closes"

    def test_passive_merge_keeps_equal_story_and_overlay_plan_rows(self):
        from vnflight.handlers import (
            HandlerContext,
            _merge_passive_overlay_text,
            render_tool_result_text,
        )

        ctx = HandlerContext(client=MockClient())
        out = {
            "text": "A\nROW\nC",
            "_story_render_sections": [{
                "channel": "text", "text": "A\nROW\nC"}],
        }
        _merge_passive_overlay_text(ctx, out, {"overlay_texts": ["ROW"]})

        assert out["screen_text"] == "ROW"
        assert render_tool_result_text(out) == "A\nROW\nC\n\nROW"
        assert out["_overlay_deliveries"] == [{
            "id": 1, "text": "ROW", "channel": "screen_text"}]

    def test_json_format_receives_structured_rows(self):
        from vnflight.handlers import (
            HandlerContext, _merge_passive_overlay_text)

        ctx = HandlerContext(client=MockClient())
        out: dict = {}
        _merge_passive_overlay_text(
            ctx, out, _passive_terminal_screen(), fmt="json")
        assert out["screen_text"] == ECHO_TERMINAL_ROWS

    def test_json_keeps_equal_story_and_overlay_occurrences(self):
        from vnflight.handlers import (
            HandlerContext, _merge_passive_overlay_text)

        ctx = HandlerContext(client=MockClient())
        out = {
            "story": [{"type": "narration", "text": "ECHO-7> SAME ROW"}],
        }
        _merge_passive_overlay_text(
            ctx,
            out,
            {"overlay_texts": ["ECHO-7> SAME ROW"]},
            fmt="json",
        )

        assert out["screen_text"] == ["ECHO-7> SAME ROW"]
        assert out["_overlay_deliveries"] == [{
            "id": 1,
            "text": "ECHO-7> SAME ROW",
            "channel": "screen_text",
        }]

    def test_stale_shorter_rescrape_does_not_redeliver_the_panel(self):
        """/screen serves the last push; a short read is stale, not a rewrite."""
        from vnflight.handlers import (
            HandlerContext, _merge_passive_overlay_text)

        ctx = HandlerContext(client=MockClient())
        screen = _passive_terminal_screen()
        _merge_passive_overlay_text(ctx, {}, screen)

        stale = dict(screen)
        stale["overlay_texts"] = ECHO_TERMINAL_ROWS[:2]
        out: dict = {}
        _merge_passive_overlay_text(ctx, out, stale)
        assert "screen_text" not in out

        grown = dict(screen)
        grown["overlay_texts"] = ECHO_TERMINAL_ROWS + ["ONE MORE."]
        after: dict = {}
        _merge_passive_overlay_text(ctx, after, grown)
        assert after["screen_text"] == "ONE MORE."

    def test_cached_screen_behind_cursor_cannot_leak_into_later_scene(self):
        from vnflight.handlers import (
            HandlerContext, _merge_passive_overlay_text)

        client = MockClient()
        client.cursor = 30
        ctx = HandlerContext(client=client)
        stale = {
            "_seq": 20,
            "overlay_texts": ["PENDING CHANGE", "+3/h"],
            "overlay_texts_by_screen": {
                "power_allocation_screen": ["PENDING CHANGE", "+3/h"],
            },
            "overlay_screens": ["power_allocation_screen"],
            "overlay_generations": {"power_allocation_screen": "1"},
            "passive_overlay_delta": ["PENDING CHANGE", "+3/h"],
        }
        out: dict = {}

        _merge_passive_overlay_text(ctx, out, stale)

        assert "screen_text" not in out
        assert "_overlay_deliveries" not in out

        # A genuinely newer screen remains a valid look-ahead source and only
        # its appended row is delivered after the stale snapshot seeded state.
        newer = {
            **stale,
            "_seq": 40,
            "overlay_texts": ["PENDING CHANGE", "+3/h", "APPLY READY"],
            "overlay_texts_by_screen": {
                "power_allocation_screen": [
                    "PENDING CHANGE", "+3/h", "APPLY READY",
                ],
            },
            "passive_overlay_delta": ["APPLY READY"],
        }
        after: dict = {}
        _merge_passive_overlay_text(ctx, after, newer)
        assert "screen_text" not in after
        client.cursor = 40
        _merge_passive_overlay_text(
            ctx, after, screen=None, sample_live=False)
        assert after["screen_text"] == "APPLY READY"
