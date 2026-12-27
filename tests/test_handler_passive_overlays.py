"""Transactional act regression, scripted bridge client, and passive-overlay handler tests."""

from credential_helpers import bound_act_command, scripted_credential

import threading
import time

import pytest
from dataclasses import dataclass, field, replace
from typing import Any
from unittest.mock import ANY
from vnflight.delivery_ownership import ActionDeliveryOwnership
from vnflight.presentation import presentation_snapshot
from vnflight import format as vnflight_format


# ---------------------------------------------------------------------------
# Mock client
# ---------------------------------------------------------------------------

from host_spec_helpers import (
    MockClient,
    MockWaitResult,
    ScriptedBridgeClient,
    _scraped_button_state,
    _script_button_states,
    _state_with_decision,
)


def _menu_state(*labels, request_id="menu-1"):
    """Minimal rendered-menu state: numeric acts are a reply to a rendered
    numbered list, so tests that act by number need one on screen."""
    return {
        "status": "waiting_for_input",
        "pending_request": {
            "type": "choice_request",
            "id": request_id,
            "choices": list(labels),
        },
        "game_state": {
            "interactions": [
                {"source": "choice", "type": "choice", "index": i,
                 "display_label": label, "disabled": False}
                for i, label in enumerate(labels, 1)
            ],
        },
    }


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def client():
    return MockClient()


@pytest.fixture
def ctx(client):
    from vnflight.handlers import HandlerContext
    return HandlerContext(client=client)


@pytest.fixture
def mock_credential_session(ctx, tmp_path):
    # Handler tests script the child receipt; real persistence/authority is
    # exercised by test_session_runtime and the CLI subprocess tests.
    from types import SimpleNamespace
    runtime = SimpleNamespace(path=tmp_path / "session.json", data_dir=tmp_path,
        refresh=lambda: None,
        client=lambda selector=None: SimpleNamespace(credential=scripted_credential(
            ctx.client.bridge_url, selector or 1)))
    ctx.client.session_runtime = runtime
    def bind(credential):
        ctx.client.credential = credential
        ctx.client.token = credential.token
        ctx.client.slot_prefix = "/" + str(credential.binding.slot_id)
    ctx.client.bind_credential = bind
    return runtime


# ---------------------------------------------------------------------------
# handle_act
# ---------------------------------------------------------------------------

def _last_wait_call(client) -> dict:
    """The kwargs of the last client.wait() call."""
    for name, payload in reversed(client.calls):
        if name == "wait":
            return payload
    raise AssertionError("client.wait() was never called")


def _wait_kwargs(client) -> dict:
    """Last wait() kwargs minus the callback for forwarding assertions."""
    return {
        key: value
        for key, value in _last_wait_call(client).items()
        if key != "on_events"
    }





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


# ---------------------------------------------------------------------------
# Passive overlay scrollback (Echoes of Tomorrow's live terminal)
#
# The shim reports mod-registered overlay screens' text in overlay_texts for
# passive (blocking=False) registrations too, but build_state_data() only
# reads that field when overlay_active is set -- which the shim raises for
# BLOCKING overlays only.  A passive scrollback panel therefore reached the
# agent through no channel at all, and wait() at Echoes' ECHO-7 terminal
# returned the stats line and the question list with none of the questions'
# context, in a recorded Echoes run.
# ---------------------------------------------------------------------------

ECHO_TERMINAL_ROWS = [
    "AETHON TERMINAL // LIVE FEED",
    "ECHO-7>",
    "ELARA. I DETECT STORM INTERFERENCE ON THE ARRAY.",
    "OUR TIME IS LIMITED. CHOOSE YOUR QUESTIONS CAREFULLY.",
    "QUESTION WINDOW - 16 MIN // CARRIER LOSS: 2%",
]


def _passive_terminal_screen():
    """A screen_content snapshot shaped like Echoes' live terminal."""
    return {
        "type": "screen_content",
        "texts": ["QUESTION WINDOW - 16 MIN // CARRIER LOSS: 2%"],
        "screens": ["crt_overlay", "echo_terminal_live"],
        "overlay_texts": list(ECHO_TERMINAL_ROWS),
        # No overlay_active: echo_terminal_live is registered blocking=False.
    }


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
    def test_older_overlay_rows_precede_story_after_promotion(self):
        from vnflight.handlers import (
            _merge_newer_render, render_tool_result_text,
        )

        result = {
            "screen_text": "DOCUMENT HEADER",
            "_overlay_deliveries": [{
                "id": 1,
                "text": "DOCUMENT HEADER",
                "channel": "screen_text",
            }],
        }
        later = {
            "text": "DOCUMENT TAIL",
            "_overlay_deliveries": [{
                "id": 2,
                "text": "DOCUMENT TAIL",
                "channel": "story",
            }],
        }

        _merge_newer_render(result, later, keep_story=False)

        rendered = render_tool_result_text(result)
        assert rendered.index("DOCUMENT HEADER") < rendered.index("DOCUMENT TAIL")
        assert result["_overlay_deliveries"] == [
            {"id": 1, "text": "DOCUMENT HEADER", "channel": "screen_text"},
            {"id": 2, "text": "DOCUMENT TAIL", "channel": "story"},
        ]

    def test_wait_reconciles_sampled_stats_with_live_state(self, simulated_host_time):
        from vnflight.handlers import HandlerContext, handle_wait

        client = MockClient()
        client._wait_result = MockWaitResult(events=[{
            "type": "stats_update",
            "changed": {"time_remaining": 285},
            "previous": {"time_remaining": 295},
            "_ts": 100.0,
        }])
        client._game_state = {
            "_stats_ts": 101.0,
            "stats": {
                "time_remaining": 265,
                "_summary": "Time left: 4h 25m",
            },
        }
        ctx = HandlerContext(client=client)

        out = handle_wait(ctx, {"timeout": 0.1})

        assert "time_remaining: 265" in out["status"]
        assert "time_remaining: 285" not in out["status"]
        assert "(-10)" not in out["status"]
        assert "Time left: 4h 25m" in out["_footer"]

    def test_wait_keeps_update_newer_than_cached_game_state(self, simulated_host_time):
        from vnflight.handlers import HandlerContext, handle_wait

        client = MockClient()
        client._wait_result = MockWaitResult(events=[{
            "type": "stats_update",
            "changed": {"time_remaining": 285},
            "previous": {"time_remaining": 295},
            "_ts": 102.0,
        }])
        client._game_state = {
            "_stats_ts": 101.0,
            "stats": {"time_remaining": 295},
        }

        out = handle_wait(HandlerContext(client=client), {"timeout": 0.1})

        assert "time_remaining: 285 (-10)" in out["status"]
        assert "time_remaining: 295" not in out["status"]

    def test_wait_omits_summary_that_contradicts_delivered_stats(self, simulated_host_time):
        from vnflight.handlers import HandlerContext, handle_wait

        client = MockClient()
        client._wait_result = MockWaitResult(events=[{
            "type": "stats_update", "changed": {
                "time_remaining": 22, "aria_integrity": 61}, "_ts": 102.0,
        }])
        client._game_state = {
            "_stats_ts": 101.0,
            "stats": {"time_remaining": 36, "aria_integrity": 62,
                      "_summary": "Time left: 36m | ARIA: 62%"},
        }
        out = handle_wait(HandlerContext(client=client), {"timeout": 0.1})
        assert "time_remaining: 22" in out["status"]
        assert "_footer" not in out

    def test_stat_reconciliation_compares_latest_update_per_stat(self):
        from vnflight.handlers import _reconcile_status_stats_with_current

        data = {"status": {"stats": [
            {"stat": "time_remaining", "value": 285, "delta": -10},
            {"stat": "aria_integrity", "value": 90, "delta": -2},
        ]}}
        _reconcile_status_stats_with_current(
            data,
            {"stats": {"time_remaining": 280, "aria_integrity": 92}},
            events=[
                {"type": "stats_update", "changed": {
                    "time_remaining": 285}, "_ts": 100.0},
                {"type": "stats_update", "changed": {
                    "aria_integrity": 90}, "_ts": 102.0},
            ],
            game_state={"_stats_ts": 101.0},
        )

        assert data["status"]["stats"] == [
            {"stat": "time_remaining", "value": 280},
            {"stat": "aria_integrity", "value": 90, "delta": -2},
        ]

    def test_transcript_rescue_is_not_replayed_by_the_next_drain(self, simulated_host_time):
        from vnflight.handlers import HandlerContext, handle_wait

        client = MockClient()
        pending = {
            "type": "choice_request",
            "id": "next-menu",
            "choices": ["Continue"],
        }
        first = MockWaitResult(
            events=[{"type": "narration", "text": "First.", "_seq": 10}],
            pending=pending,
        )
        second = MockWaitResult(events=[
            {"type": "narration", "text": "Rescued late.", "_seq": 11},
            {"type": "narration", "text": "Actually new.", "_seq": 12},
        ])
        waits = [first, second]
        client._transcript = [
            {"type": "narration", "text": "First.", "_seq": 10},
            {"type": "narration", "text": "Rescued late.", "_seq": 11},
        ]

        def delayed_wait(timeout=60, **kw):
            return waits.pop(0)

        client.wait = delayed_wait
        ctx = HandlerContext(client=client)

        rescued = handle_wait(ctx, {"timeout": 0.1})
        drained = handle_wait(ctx, {"timeout": 0.1})

        assert rescued["text"].splitlines() == ["First.", "Rescued late."]
        assert drained["text"] == "Actually new."

    def test_transcript_rescue_skips_rows_delivered_by_a_newer_action(self, simulated_host_time):
        """An old nonce must not rescue a newer act twice."""
        from vnflight.client import BridgeClient
        from vnflight.handlers import HandlerContext, handle_wait

        client = MockClient()
        pending = {
            "type": "choice_request",
            "id": "stale-successor",
            "choices": ["Continue"],
        }
        client._wait_result = MockWaitResult(
            events=[{
                "type": "narration",
                "text": "Old receipt tail.",
                "action_id": 84,
                "_seq": 250,
            }],
            pending=pending,
        )
        replayed = {
            "type": "dialogue",
            "character": "Dr. Chen",
            "text": "This is about the storm.",
            "action_id": 87,
            "_seq": 262,
        }
        genuinely_new = {
            "type": "dialogue",
            "character": "Dr. Voss",
            "text": "She sent me something.",
            "action_id": 87,
            "_seq": 263,
        }
        client._transcript = [
            client._wait_result.events[0], replayed, genuinely_new,
        ]
        ledger = BridgeClient("http://127.0.0.1:18385", slot_prefix="/1", credential=scripted_credential('http://127.0.0.1:18385','/1'))
        ledger._record_delivered_action_events([(87, 262)])
        client.claim_undelivered_action_events = (
            ledger.claim_undelivered_action_events)
        ctx = HandlerContext(client=client)

        out = handle_wait(ctx, {"timeout": 0.1})

        assert "This is about the storm." not in out["text"]
        assert out["text"].splitlines() == [
            "Old receipt tail.", "[Dr. Voss] She sent me something.",
        ]
        assert (87, 263) in ledger._delivered_action_events

    def test_transcript_rescue_uses_future_transaction_generation(self, simulated_host_time):
        """A successor receipt can precede authoritative /state catch-up."""
        from vnflight.client import BridgeClient
        from vnflight.handlers import HandlerContext, handle_wait

        client = MockClient()
        pending = {
            "type": "choice_request",
            "id": "new-run-menu",
            "choices": ["Continue"],
        }
        client._wait_result = MockWaitResult(
            events=[{
                "type": "narration", "text": "New opening.",
                "action_id": 10, "_seq": 1,
            }],
            pending=pending,
            transaction={"reset_generation": 5},
        )
        late_copy = {
            "type": "dialogue", "text": "Already delivered by receipt.",
            "action_id": 10, "_seq": 2,
        }
        client._transcript = [client._wait_result.events[0], late_copy]
        ledger = BridgeClient("http://127.0.0.1:18385", slot_prefix="/1", credential=scripted_credential('http://127.0.0.1:18385','/1'))
        ledger._action_delivery_reset_generation = 4
        ledger._record_delivered_action_events(
            [(10, 2)], reset_generation=5,
        )
        client.claim_undelivered_action_events = (
            ledger.claim_undelivered_action_events)

        out = handle_wait(HandlerContext(client=client), {"timeout": 0.1})

        assert out["text"] == "New opening."
        assert ledger._delivered_action_event_ownership == {(5, 10, 2)}

    def test_same_slot_timeline_reconcile_preserves_known_generation(self):
        from vnflight.client import BridgeClient
        from vnflight.handlers import (
            HandlerContext, _reconcile_applied_timeline_jump,
        )

        client = BridgeClient("http://127.0.0.1:18385", slot_prefix="/1", credential=scripted_credential('http://127.0.0.1:18385','/1'))
        client._action_delivery_reset_generation = 5
        client._record_delivered_action_events([(10, 2)])
        client._track_action_nonce("before-load")
        ctx = HandlerContext(client=client)

        _reconcile_applied_timeline_jump(ctx)

        assert client._action_delivery_reset_generation == 5
        assert client._delivered_action_events == {(10, 2)}
        assert client._active_action_nonces == []
        assert client._next_auto_action_nonce() is None

    def test_unknown_load_cannot_auto_drain_preload_transaction(self):
        from unittest.mock import patch
        from vnflight.client import BridgeClient
        from vnflight.handlers import HandlerContext, handle_load

        client = BridgeClient("http://127.0.0.1:18385", slot_prefix="/1", credential=scripted_credential('http://127.0.0.1:18385','/1'))
        client._action_delivery_reset_generation = 5
        client._track_action_nonce("before-load")
        client.command = lambda *_args, **_kwargs: {
            "ok": False,
            "acceptance_unknown": True,
            "reason": "transport_timeout_after_submission",
        }
        ctx = HandlerContext(client=client)

        load_result = handle_load(ctx, {"slot": "1"})
        fresh = {"type": "narration", "text": "After load.", "_seq": 1}
        requested_paths = []

        def get(path, **_kwargs):
            requested_paths.append(path)
            if path == "/state":
                return 200, {
                    "reset_generation": 5,
                    "event_counter": 1,
                    "transcript": [fresh],
                }
            return 404, {}

        with patch.object(client, "_get", side_effect=get):
            waited = client.wait(timeout=0.1)

        assert load_result["acceptance_unknown"] is True
        assert waited.events == [fresh]
        assert "/transaction" not in requested_paths

    def test_native_lifecycle_boundary_retires_old_auto_nonces(self):
        from vnflight.client import BridgeClient
        from vnflight.handlers import (
            HandlerContext, _observe_timeline_boundaries,
        )

        client = BridgeClient("http://127.0.0.1:18385", slot_prefix="/1", credential=scripted_credential('http://127.0.0.1:18385','/1'))
        client._track_action_nonce("before-native-load")
        ctx = HandlerContext(client=client)

        _observe_timeline_boundaries(ctx, [{
            "type": "game_resumed",
            "_source_id": "game",
            "_source_seq": 20,
        }])

        assert client._active_action_nonces == []
        assert client._auto_action_nonce_retired == {
            "before-native-load": "timeline_reset",
        }

    def test_lifecycle_boundary_preserves_its_scoped_action_continuation(self):
        from unittest.mock import patch
        from vnflight.client import BridgeClient
        from vnflight.handlers import (
            HandlerContext, _observe_timeline_boundaries,
        )

        client = BridgeClient("http://127.0.0.1:18385", slot_prefix="/1", credential=scripted_credential('http://127.0.0.1:18385','/1'))
        client._action_delivery_reset_generation = 5
        client._track_action_nonce("old-action")
        client._track_action_nonce("start-action")
        ctx = HandlerContext(client=client)

        _observe_timeline_boundaries(
            ctx,
            [{
                "type": "game_started",
                "action_id": 10,
                "_source_id": "game",
                "_source_seq": 1,
                "_seq": 1,
            }],
            preserve_action_nonce="start-action",
            preserve_action_id=10,
        )

        trailing = {
            "type": "narration",
            "text": "The new opening continues.",
            "action_id": 10,
            "_seq": 2,
        }
        transaction = {
            "action_nonce": "start-action",
            "action_id": 10,
            "reset_generation": 5,
            "transaction_state": "settled",
            "pending": False,
            "events": [trailing],
        }
        with patch.object(
            client, "_get", return_value=(200, {"transaction": transaction}),
        ):
            continued = client.wait(
                timeout=1, action_nonce="start-action",
            )

        assert client._active_action_nonces == []
        assert client._auto_action_nonce_retired["old-action"] == (
            "timeline_reset"
        )
        assert continued.events == [trailing]

    def test_bridge_owned_start_boundary_survives_handler_composition(self):
        import time
        from unittest.mock import patch
        from vnflight.bridge import GameState
        from vnflight.client import BridgeClient
        from vnflight.handlers import HandlerContext, handle_wait

        state = GameState()
        state.set_pending_request({
            "type": "choice_request", "id": "menu", "choices": ["Start"],
        })
        command = {
            "name": "act", "args": {"index": 1}, "nonce": "start-action",
            "reset_generation": 0,
        }
        ok, message, _ack = state.submit_command_with_ack(command)
        assert ok is True, message
        assert state.consume_command() == bound_act_command(state, command)
        state.push_event({
            "type": "command_result", "command": "act",
            "nonce": "start-action", "success": True,
        })
        state.push_event({"type": "game_started"})
        record = state._act_transactions["start-action"]
        record["gate_released"] = True
        record["gate_released_by"] = "test_boundary"
        record["gate_released_at"] = time.time()
        assert state.get_action_transaction(
            "start-action")["admission_open"] is True

        client = BridgeClient("http://127.0.0.1:18385", slot_prefix="/1", credential=scripted_credential('http://127.0.0.1:18385','/1'))
        client._track_action_nonce("start-action")

        def get(path, params=None, **_kwargs):
            params = params or {}
            if path == "/transaction":
                if "ack" in params:
                    status = state.acknowledge_action_events(
                        "start-action", int(params["ack"]),
                    )
                    return (200, {"ok": True}) if status == "ok" else (500, {})
                return 200, {"transaction": state.get_action_transaction(
                    "start-action",
                )}
            if path == "/state":
                return 200, state.get_state()
            if path == "/game-state":
                return 200, {"game_state": None}
            if path == "/screen":
                return 200, {"screen": None}
            if path == "/pending":
                return 200, {"pending": state.pending_request}
            if path == "/transcript":
                return 200, {"transcript": list(state.transcript)}
            return 404, {}

        ctx = HandlerContext(client=client)
        with patch.object(client, "_get", side_effect=get):
            handle_wait(ctx, {
                "action_nonce": "start-action",
                "_return_on_admission": True,
                "timeout": 1,
            })
            assert client._active_action_nonces == ["start-action"]
            assert "start-action" not in client._auto_action_nonce_retired

            state.push_event({
                "type": "narration", "text": "The opening continues.",
            })
            continued = client.wait(
                timeout=0.1, action_nonce="start-action",
            )

        # The start crossed by this action is confirmed in its own scope,
        # immediately before the line that confirms it (FR-27).
        assert [(event.get("type"), event.get("text")) for event in continued.events] == [
            ("gameplay_confirmed", None), ("narration", "The opening continues."),
        ]

    def test_wait_boundary_preserves_owner_and_newer_active_actions(
        self, monkeypatch,
    ):
        """An older Start receipt cannot tombstone a newer accepted act."""
        from vnflight import handlers
        from vnflight.client import BridgeClient

        client = BridgeClient("http://127.0.0.1:18385", slot_prefix="/1", credential=scripted_credential('http://127.0.0.1:18385','/1'))
        client._track_action_nonce("older-action", 9)
        client._track_action_nonce("start-action", 10)
        client._track_action_nonce("newer-action", 11)
        pending = {
            "id": "new-run-menu",
            "type": "choice_request",
            "choices": ["Continue"],
        }
        result = MockWaitResult(
            events=[{
                "type": "game_started",
                "action_id": 10,
                "_source_id": "game",
                "_source_seq": 20,
                "_seq": 20,
            }, {
                "type": "choice_request",
                "id": "new-run-menu",
                "choices": ["Continue"],
                "action_id": 10,
                "_seq": 21,
            }],
            pending=pending,
            transaction={
                "action_nonce": "start-action",
                "action_id": 10,
                "reset_generation": 5,
                "transaction_state": "settled",
            },
        )
        monkeypatch.setattr(client, "wait", lambda **_kwargs: result)
        monkeypatch.setattr(client, "game_state", lambda **_kwargs: None)
        monkeypatch.setattr(client, "transcript", lambda **_kwargs: [])
        monkeypatch.setattr(client, "state", lambda **_kwargs: {
            "status": "playing", "pending_request": pending,
        })
        monkeypatch.setattr(client, "pending", lambda **_kwargs: pending)
        from vnflight import overlay_presentation
        monkeypatch.setattr(handlers, "_get_screen", lambda *_a, **_k: None)
        monkeypatch.setattr(
            overlay_presentation, "_get_screen", lambda *_a, **_k: None)

        handlers.handle_wait(
            handlers.HandlerContext(client=client),
            {"timeout": 0.1, "action_nonce": "start-action"},
        )

        assert client._active_action_nonces == [
            "start-action", "newer-action",
        ]
        assert client._auto_action_nonce_retired == {
            "older-action": "timeline_reset",
        }

    def test_wait_uses_latest_fresh_boundary_for_action_preservation(
        self, monkeypatch,
    ):
        from vnflight import handlers
        from vnflight.client import BridgeClient

        client = BridgeClient("http://127.0.0.1:18385", slot_prefix="/1", credential=scripted_credential('http://127.0.0.1:18385','/1'))
        client._track_action_nonce("first-start", 10)
        client._track_action_nonce("current-load", 20)
        result = MockWaitResult(
            events=[{
                "type": "game_started", "action_id": 10,
                "_source_id": "game", "_source_seq": 10, "_seq": 10,
            }, {
                "type": "game_resumed", "action_id": 20,
                "_source_id": "game", "_source_seq": 20, "_seq": 20,
            }],
            transaction={
                "action_nonce": "first-start", "action_id": 10,
                "reset_generation": 5, "transaction_state": "settled",
            },
        )
        monkeypatch.setattr(client, "wait", lambda **_kwargs: result)
        monkeypatch.setattr(client, "game_state", lambda **_kwargs: None)
        monkeypatch.setattr(client, "transcript", lambda **_kwargs: [])
        monkeypatch.setattr(client, "state", lambda **_kwargs: {
            "status": "playing",
        })
        monkeypatch.setattr(client, "pending", lambda **_kwargs: None)
        from vnflight import overlay_presentation
        monkeypatch.setattr(handlers, "_get_screen", lambda *_a, **_k: None)
        monkeypatch.setattr(
            overlay_presentation, "_get_screen", lambda *_a, **_k: None)

        handlers.handle_wait(
            handlers.HandlerContext(client=client),
            {"timeout": 0.1, "action_nonce": "first-start"},
        )

        assert client._active_action_nonces == ["current-load"]
        assert client._auto_action_nonce_retired == {
            "first-start": "timeline_reset",
        }

    def test_unowned_lifecycle_does_not_preserve_scoped_old_nonce(self):
        from vnflight.handlers import HandlerContext, handle_wait

        client = MockClient()
        client._active_action_nonces = ["old-action"]
        client._wait_result = MockWaitResult(
            events=[{
                "type": "game_resumed",
                "action_id": 99,
                "_source_id": "native-load",
                "_source_seq": 1,
                "_seq": 1,
            }],
            transaction={
                "action_nonce": "old-action",
                "action_id": 10,
                "reset_generation": 5,
            },
        )
        ctx = HandlerContext(client=client)

        handle_wait(ctx, {"timeout": 0.1})

        assert client._active_action_nonces == []

    def test_transcript_rescue_receipts_survive_new_game_boundary(self):
        from vnflight.handlers import HandlerContext, handle_wait

        client = MockClient()
        client._wait_result = MockWaitResult(events=[
            {"type": "game_started", "_seq": 1},
            {"type": "narration", "text": "A genuinely new line.", "_seq": 11},
        ])
        ctx = HandlerContext(client=client)
        ctx.overlay.transcript_rescued_seqs.add(11)

        out = handle_wait(ctx, {"timeout": 0.1})

        assert "A genuinely new line." not in out.get("text", "")
        assert ctx.overlay.transcript_rescued_seqs == {11}

    def test_drained_durable_overlay_rows_publish_without_ledger_bookkeeping(
        self,
    ):
        """Receipt tuples stay in the ctx ledger, never in delivered records."""
        from vnflight.handlers import HandlerContext, handle_wait
        from vnflight.overlay_presentation import (
            _OVERLAY_LEDGER_RECORD_KEYS,
        )

        client = MockClient()
        client._wait_result = MockWaitResult(events=[
            {"type": "narration", "text": "Before the terminal."},
            {
                "type": "screen_content",
                "_seq": 2,
                "_source_id": "game-a",
                "_source_seq": 2,
                "passive_overlay_snapshot": True,
                "passive_overlay_delta": ["ECHO-7> IT IS FROM WHEN."],
                "screens": ["echo_terminal_live"],
                "overlay_screens": ["echo_terminal_live"],
                "overlay_generations": {"echo_terminal_live": "7"},
                "overlay_texts": ["ECHO-7> IT IS FROM WHEN."],
                "texts": ["ECHO-7> IT IS FROM WHEN."],
            },
            {"type": "narration", "text": "After the terminal."},
        ], pending={
            "type": "choice_request",
            "id": "after-terminal",
            "choices": ["Continue"],
        }, screen={
            "screens": ["echo_terminal_live"],
            "overlay_screens": ["echo_terminal_live"],
            "overlay_generations": {"echo_terminal_live": "7"},
            "overlay_texts": ["ECHO-7> IT IS FROM WHEN."],
        })
        ctx = HandlerContext(client=client)

        out = handle_wait(ctx, {"timeout": 0.1})

        assert out["text"].splitlines() == [
            "Before the terminal.",
            "ECHO-7> IT IS FROM WHEN.",
            "After the terminal.",
        ]
        # The durable path really ran: the row's receipt is in the ledger...
        assert ("game-a", "2", 0) in ctx.overlay.durable_receipts
        # ...and the public delivery record carries none of the bookkeeping.
        story_records = [
            record for record in out["_overlay_deliveries"]
            if record.get("channel") == "story"
        ]
        assert [record["text"] for record in story_records] == [
            "ECHO-7> IT IS FROM WHEN.",
        ]
        for record in out["_overlay_deliveries"]:
            assert not (set(record) & set(_OVERLAY_LEDGER_RECORD_KEYS)), record

    def test_drained_overlay_rows_keep_their_story_chronology(self):
        from vnflight.handlers import HandlerContext, handle_wait

        client = MockClient()
        client._wait_result = MockWaitResult(events=[
            {"type": "narration", "text": "Before the terminal."},
            {
                "type": "screen_content",
                "_seq": 2,
                "passive_overlay_snapshot": True,
                "screens": ["echo_terminal_live"],
                "overlay_screens": ["echo_terminal_live"],
                "overlay_generations": {"echo_terminal_live": "7"},
                "overlay_texts": ["ECHO-7> IT IS FROM WHEN."],
                "texts": ["ECHO-7> IT IS FROM WHEN."],
            },
            {"type": "narration", "text": "After the terminal."},
        ], pending={
            "type": "choice_request",
            "id": "after-terminal",
            "choices": ["Continue"],
        }, screen={
            "screens": ["echo_terminal_live"],
            "overlay_screens": ["echo_terminal_live"],
            "overlay_generations": {"echo_terminal_live": "7"},
            "overlay_texts": [
                "ECHO-7> IT IS FROM WHEN.",
                "ECHO-7> ONE MORE THING.",
            ],
        })
        ctx = HandlerContext(client=client)

        out = handle_wait(ctx, {"timeout": 0.1})

        assert out["text"].splitlines() == [
            "Before the terminal.",
            "ECHO-7> IT IS FROM WHEN.",
            "After the terminal.",
        ]
        assert out["screen_text"] == "ECHO-7> ONE MORE THING."
        assert out["_overlay_deliveries"] == [
            {
                "id": 1,
                "text": "ECHO-7> IT IS FROM WHEN.",
                "_bridge_seq": 2,
                "channel": "story",
            },
            {
                "id": 2,
                "text": "ECHO-7> ONE MORE THING.",
                "channel": "screen_text",
            },
        ]

    def test_wait_delivers_passive_overlay_scrollback(self):
        from vnflight.handlers import HandlerContext, handle_wait

        client = MockClient()
        screen = _passive_terminal_screen()
        client._wait_result = MockWaitResult(
            events=[{
                "type": "stats_update",
                "stats": [{"stat": "evidence_count", "value": 4}],
            }],
            screen=screen,
        )
        client._state = {"screen": screen}
        client._game_state = {
            "interactions": [
                {
                    "id": "1",
                    "display_label": "What is coming? Tell me everything.",
                    "type": "choice",
                    "source": "button",
                    "screen": "echo_terminal_choice",
                    "index": 1,
                    "action_names": ["Return"],
                },
            ],
        }
        ctx = HandlerContext(client=client)

        out = handle_wait(ctx, {"timeout": 0.1})

        assert "ELARA. I DETECT STORM INTERFERENCE ON THE ARRAY." in (
            out["screen_text"])
        # The cost banner is written immediately before the choice screen
        # opens; it must arrive WITH the question list, not an interaction
        # later ("terminal Q&A one-late render").
        assert "CARRIER LOSS: 2%" in out["screen_text"]

    def test_scrollback_is_not_redelivered(self):
        """An append-only log must cost each row occurrence once."""
        from vnflight.handlers import (
            HandlerContext, _merge_passive_overlay_text)

        ctx = HandlerContext(client=MockClient())
        screen = _passive_terminal_screen()

        first: dict = {}
        _merge_passive_overlay_text(ctx, first, screen)
        assert first["screen_text"].splitlines() == ECHO_TERMINAL_ROWS

        second: dict = {}
        _merge_passive_overlay_text(ctx, second, screen)
        assert "screen_text" not in second

        grown = dict(screen)
        grown["overlay_texts"] = ECHO_TERMINAL_ROWS + ["I AM NOT JUST A PROBE."]
        third: dict = {}
        _merge_passive_overlay_text(ctx, third, grown)
        assert third["screen_text"] == "I AM NOT JUST A PROBE."

    def test_repeated_rows_are_delivered_by_position(self):
        from vnflight.handlers import (
            HandlerContext, _merge_passive_overlay_text)

        ctx = HandlerContext(client=MockClient())
        first: dict = {}
        _merge_passive_overlay_text(
            ctx, first, {"overlay_texts": ["ECHO-7>"]})
        first_id = first["_overlay_deliveries"][0]["id"]

        second: dict = {}
        _merge_passive_overlay_text(
            ctx, second, {"overlay_texts": ["ECHO-7>", "ECHO-7>"]})

        assert second["screen_text"] == "ECHO-7>"
        assert second["_overlay_deliveries"][0]["id"] != first_id

    def test_divergent_snapshot_starts_a_new_panel_generation(self):
        from vnflight.handlers import (
            HandlerContext, _merge_passive_overlay_text)

        ctx = HandlerContext(client=MockClient())
        old: dict = {}
        _merge_passive_overlay_text(
            ctx, old,
            {"screens": ["echo_terminal_live"],
             "overlay_texts": ["OLD HEADER", "SHARED ROW"]},
        )

        reset: dict = {}
        _merge_passive_overlay_text(
            ctx, reset,
            {"screens": ["echo_terminal_live"],
             "overlay_texts": ["NEW HEADER", "SHARED ROW"]},
        )

        assert reset["screen_text"].splitlines() == [
            "NEW HEADER", "SHARED ROW",
        ]

    def test_midwrite_divergence_delivers_from_divergent_row_only(self):
        """A scrape that caught a row mid-type must not re-print the panel.

        Terra's Echoes run saw whole audit/terminal blocks duplicated: the
        ledger held [.., "Loa"] (typewriter partial), the next scrape read
        [.., "Loading complete.", ..], no scroll overlap matched, and
        delivery restarted from row 0.
        """
        from vnflight.handlers import (
            HandlerContext, _merge_passive_overlay_text)

        ctx = HandlerContext(client=MockClient())
        first: dict = {}
        _merge_passive_overlay_text(ctx, first, {
            "screens": ["echo_terminal_live"],
            "overlay_texts": ["AUDIT LOG:", "REC 001 SEALED", "Loa"],
        })
        assert first["screen_text"].splitlines() == [
            "AUDIT LOG:", "REC 001 SEALED", "Loa",
        ]

        second: dict = {}
        _merge_passive_overlay_text(ctx, second, {
            "screens": ["echo_terminal_live"],
            "overlay_texts": [
                "AUDIT LOG:", "REC 001 SEALED",
                "Loading complete.", "REC 002 SEALED",
            ],
        })
        assert second["screen_text"].splitlines() == [
            "Loading complete.", "REC 002 SEALED",
        ]

    def test_scroll_overlap_still_wins_over_common_prefix(self):
        """Scrolling delivers the appended tail, never re-prints the body."""
        from vnflight.handlers import (
            HandlerContext, _merge_passive_overlay_text)

        ctx = HandlerContext(client=MockClient())
        first: dict = {}
        _merge_passive_overlay_text(ctx, first, {
            "screens": ["echo_terminal_live"],
            "overlay_texts": ["ROW A", "ROW B", "ROW C"],
        })

        scrolled: dict = {}
        _merge_passive_overlay_text(ctx, scrolled, {
            "screens": ["echo_terminal_live"],
            "overlay_texts": ["ROW B", "ROW C", "ROW D"],
        })
        assert scrolled["screen_text"] == "ROW D"

    def test_pinned_header_does_not_break_rolling_body_overlap(self):
        """A fixed terminal title must not make a rolling body redeliver."""
        from vnflight.handlers import (
            HandlerContext, _merge_passive_overlay_text)

        ctx = HandlerContext(client=MockClient())
        first: dict = {}
        _merge_passive_overlay_text(ctx, first, {
            "overlay_screens": ["echo_terminal_live"],
            "overlay_generations": {"echo_terminal_live": "13"},
            "overlay_texts": ["LINK HELD", "ELARA.", "FOURTH OPTION", "COPY"],
        })

        rolled: dict = {}
        _merge_passive_overlay_text(ctx, rolled, {
            "overlay_screens": ["echo_terminal_live"],
            "overlay_generations": {"echo_terminal_live": "13"},
            "overlay_texts": ["LINK HELD", "FOURTH OPTION", "COPY", "I AM YOU"],
        })

        assert rolled["screen_text"] == "I AM YOU"

    def test_interpolated_row_refresh_does_not_replay_stable_tail(self):
        """A live status refresh is not a second copy of the report below it.

        A recorded Echoes run showed this with the audit panel: spending another
        ARIA point changed an earlier ``Core integrity now 73%`` row to 72%,
        after which the old delta treated FINDINGS and every report row below
        it as fresh output before the new archive rows.
        """
        from vnflight.handlers import (
            HandlerContext, _merge_passive_overlay_text)

        ctx = HandlerContext(client=MockClient())
        first: dict = {}
        _merge_passive_overlay_text(ctx, first, {
            "overlay_screens": ["echo_terminal_live"],
            "overlay_generations": {"echo_terminal_live": "15"},
            "overlay_retained_screens": ["echo_terminal_live"],
            "overlay_texts_by_screen": {
                "echo_terminal_live": [
                    "ARIA SOURCE CODE AUDIT - REPORT",
                    "Commissioned locally.",
                    "Core integrity now 73%.",
                    "FINDINGS:",
                    "1. VERIFY_TRUST",
                    "2. KEY_EXCHANGE",
                    "Annotated by ARIA.",
                ],
            },
        })

        refreshed: dict = {}
        _merge_passive_overlay_text(ctx, refreshed, {
            "overlay_screens": ["echo_terminal_live"],
            "overlay_generations": {"echo_terminal_live": "15"},
            "overlay_retained_screens": ["echo_terminal_live"],
            "overlay_texts_by_screen": {
                "echo_terminal_live": [
                    "ARIA SOURCE CODE AUDIT - REPORT",
                    "Commissioned locally.",
                    "Core integrity now 72%.",
                    "FINDINGS:",
                    "1. VERIFY_TRUST",
                    "2. KEY_EXCHANGE",
                    "Annotated by ARIA.",
                    "ARCHIVE TARGET: EVIDENCE LOG - ARMED",
                    "DRIVE LOADED",
                ],
            },
        })

        assert refreshed["screen_text"].splitlines() == [
            "ARCHIVE TARGET: EVIDENCE LOG - ARMED",
            "DRIVE LOADED",
        ]
        assert ctx.overlay.contributor_snapshots["echo_terminal_live"][2] == (
            "Core integrity now 72%.")

    def test_unequal_refresh_remains_visible_when_alignment_is_ambiguous(self):
        """Do not guess which row in an unequal replacement is new content."""
        from vnflight.handlers import _passive_overlay_delta

        previous = ["HEADER", "OLD STATUS", "FINDING 1", "FINDING 2"]
        panel = [
            "HEADER", "NEW NOTICE", "NEW STATUS",
            "FINDING 1", "FINDING 2", "APPENDED",
        ]

        assert _passive_overlay_delta(previous, panel) == panel[1:]

    def test_unrelated_screen_churn_does_not_redeliver_scrollback(self):
        from vnflight.handlers import (
            HandlerContext, _merge_passive_overlay_text)

        ctx = HandlerContext(client=MockClient())
        first: dict = {}
        _merge_passive_overlay_text(ctx, first, {
            "screens": ["echo_terminal_live"],
            "overlay_screens": ["echo_terminal_live"],
            "overlay_texts": ["RETAINED ROW"],
        })

        churned: dict = {}
        _merge_passive_overlay_text(ctx, churned, {
            "screens": ["echo_terminal_live", "echo_terminal_choice", "notify"],
            "overlay_screens": ["echo_terminal_live"],
            "overlay_texts": ["RETAINED ROW"],
        })

        assert "screen_text" not in churned

    def test_hidden_then_reopened_identical_overlay_is_delivered(self):
        from vnflight.handlers import (
            HandlerContext, _merge_passive_overlay_text)

        client = MockClient()
        client._get = lambda *args, **kwargs: (
            200, {"screen": {"screens": ["say"], "overlay_texts": []}}
        )
        ctx = HandlerContext(client=client)
        shown = {
            "screens": ["echo_terminal_live"],
            "overlay_screens": ["echo_terminal_live"],
            "overlay_texts": ["SAME ROW"],
        }
        first: dict = {}
        _merge_passive_overlay_text(ctx, first, shown)

        _merge_passive_overlay_text(
            ctx, {}, {"screens": ["say"], "overlay_texts": []})
        reopened: dict = {}
        _merge_passive_overlay_text(ctx, reopened, shown)

        assert reopened["screen_text"] == "SAME ROW"

    def test_retained_overlay_handoff_does_not_replay_identical_rows(self):
        """A choice-layer handoff is not a terminal close."""
        from vnflight.handlers import (
            HandlerContext, _merge_passive_overlay_text)

        client = MockClient()
        client._get = lambda *args, **kwargs: (
            200, {"screen": {"screens": ["echo_terminal_choice"]}}
        )
        ctx = HandlerContext(client=client)
        shown = {
            "screens": ["echo_terminal_live"],
            "overlay_screens": ["echo_terminal_live"],
            "overlay_retained_screens": ["echo_terminal_live"],
            "overlay_generations": {"echo_terminal_live": "7"},
            "overlay_texts": ["BEFORE THE STORM DEEPENS"],
        }
        _merge_passive_overlay_text(ctx, {}, shown)
        _merge_passive_overlay_text(
            ctx, {}, {"screens": ["echo_terminal_choice"]})

        reopened: dict = {}
        _merge_passive_overlay_text(ctx, reopened, shown)

        assert "screen_text" not in reopened
        assert ctx.overlay.text_snapshot == ["BEFORE THE STORM DEEPENS"]

    def test_retained_overlay_new_generation_redelivers_identical_rows(self):
        """An explicit terminal clear starts a new page with repeated text."""
        from vnflight.handlers import (
            HandlerContext, _merge_passive_overlay_text)

        ctx = HandlerContext(client=MockClient())
        base = {
            "screens": ["echo_terminal_live"],
            "overlay_screens": ["echo_terminal_live"],
            "overlay_retained_screens": ["echo_terminal_live"],
            "overlay_generations": {"echo_terminal_live": "7"},
            "overlay_texts": ["SAME ROW"],
        }
        _merge_passive_overlay_text(ctx, {}, base)

        next_page = dict(base)
        next_page["overlay_generations"] = {"echo_terminal_live": "8"}
        out: dict = {}
        _merge_passive_overlay_text(ctx, out, next_page)

        assert out["screen_text"] == "SAME ROW"

    def test_blocking_overlay_text_is_left_alone_but_booked(self):
        """A blocking overlay already renders via _screen_texts."""
        from vnflight.handlers import (
            HandlerContext, _merge_passive_overlay_text)

        ctx = HandlerContext(client=MockClient())
        screen = dict(_passive_terminal_screen())
        screen["overlay_active"] = True

        out = {"screen_text": "EVIDENCE LOG"}
        _merge_passive_overlay_text(ctx, out, screen)
        assert out["screen_text"] == "EVIDENCE LOG"

    def test_equal_story_and_fresh_overlay_rows_remain_distinct(self):
        from vnflight.handlers import (
            HandlerContext, _merge_passive_overlay_text)

        ctx = HandlerContext(client=MockClient())
        out = {"text": "ELARA. I DETECT STORM INTERFERENCE ON THE ARRAY."}
        _merge_passive_overlay_text(ctx, out, _passive_terminal_screen())

        assert out["text"].count("I DETECT STORM INTERFERENCE") == 1
        assert out["screen_text"].count("I DETECT STORM INTERFERENCE") == 1
        assert "CARRIER LOSS: 2%" in out["screen_text"]

    def test_passive_merge_extends_existing_story_render_plan(self):
        from vnflight.handlers import (
            HandlerContext,
            _merge_passive_overlay_text,
            _merge_newer_render,
            render_tool_result_text,
        )

        ctx = HandlerContext(client=MockClient())
        out: dict = {}
        _merge_passive_overlay_text(ctx, out, {"overlay_texts": ["OLD"]})
        _merge_newer_render(out, {"text": "NARRATION"}, keep_story=False)
        _merge_passive_overlay_text(
            ctx, out, {"overlay_texts": ["OLD", "FRESH"]})

        assert out["screen_text"] == "OLD\nFRESH"
        assert render_tool_result_text(out) == "OLD\n\nNARRATION\n\nFRESH"

    def test_generation_change_redelivers_only_changed_contributor(self):
        from vnflight.handlers import HandlerContext, _merge_passive_overlay_text

        ctx = HandlerContext(client=MockClient())
        first_screen = {
            "overlay_texts": ["A stable", "B stable"],
            "overlay_texts_by_screen": {
                "a": ["A stable"], "b": ["B stable"]},
            "overlay_screens": ["a", "b"],
            "overlay_generations": {"a": "1", "b": "1"},
            "overlay_retained_screens": ["a", "b"],
        }
        first: dict = {}
        _merge_passive_overlay_text(ctx, first, first_screen)
        assert first["screen_text"] == "A stable\nB stable"

        second_screen = dict(first_screen)
        second_screen["overlay_generations"] = {"a": "1", "b": "2"}
        second: dict = {}
        _merge_passive_overlay_text(ctx, second, second_screen)

        assert second["screen_text"] == "B stable"
        assert [record["text"] for record in second["_overlay_deliveries"]] == [
            "B stable"]

    def test_drained_close_and_reopen_redelivers_inside_one_wait(self):
        from types import SimpleNamespace
        from vnflight.handlers import (
            HandlerContext, _book_drained_overlay_events)

        ctx = HandlerContext(client=MockClient())
        shown = {
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_texts": ["SAME"],
            "overlay_texts_by_screen": {"a": ["SAME"]},
            "overlay_screens": ["a"],
        }
        empty = {
            "type": "screen_content",
            "passive_overlay_snapshot": True,
            "overlay_texts": [],
            "overlay_texts_by_screen": {"a": []},
            "overlay_screens": ["a"],
        }
        result = SimpleNamespace(events=[
            {"type": "narration", "text": "before"},
            shown, empty, shown,
        ])

        deliveries = _book_drained_overlay_events(ctx, result)

        assert [record["text"] for record in deliveries] == ["SAME", "SAME"]

    def test_bridge_delta_prevents_fresh_context_replaying_scrollback(self):
        from types import SimpleNamespace
        from vnflight.handlers import (
            HandlerContext, _book_drained_overlay_events)

        ctx = HandlerContext(client=MockClient())
        cumulative = {
            "type": "screen_content",
            "_seq": 12,
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": ["SELECTED: SIGNAL ANALYSIS"],
            "overlay_texts": [
                "ALERT: ANOMALOUS SIGNAL DETECTED",
                "BAND: 1420.405 MHz",
                "SELECTED: SIGNAL ANALYSIS",
            ],
            "overlay_texts_by_screen": {
                "echo_terminal_live": [
                    "ALERT: ANOMALOUS SIGNAL DETECTED",
                    "BAND: 1420.405 MHz",
                    "SELECTED: SIGNAL ANALYSIS",
                ],
            },
            "overlay_screens": ["echo_terminal_live"],
            "overlay_generations": {"echo_terminal_live": "2"},
            "overlay_retained_screens": ["echo_terminal_live"],
        }
        result = SimpleNamespace(events=[
            {"type": "narration", "text": "The toolkit locks in."},
            cumulative,
        ])

        deliveries = _book_drained_overlay_events(ctx, result)

        assert [record["text"] for record in deliveries] == [
            "SELECTED: SIGNAL ANALYSIS",
        ]
        assert result.events[-1]["texts"] == ["SELECTED: SIGNAL ANALYSIS"]
        assert ctx.overlay.contributor_snapshots["echo_terminal_live"] == [
            "ALERT: ANOMALOUS SIGNAL DETECTED",
            "BAND: 1420.405 MHz",
            "SELECTED: SIGNAL ANALYSIS",
        ]

    def test_cumulative_bridge_snapshot_recovers_a_skipped_durable_row(self):
        """A command-confirmation cursor skipped one terminal row."""
        from types import SimpleNamespace
        from vnflight.handlers import (
            HandlerContext, _book_drained_overlay_events)

        ctx = HandlerContext(client=MockClient())

        def snapshot(seq, rows, row_seqs, delta):
            return {
                "type": "screen_content",
                "_seq": seq,
                "_source_id": "shim-a",
                "_source_seq": seq,
                "passive_overlay_snapshot": True,
                "passive_overlay_delta": delta,
                "overlay_texts": rows,
                "overlay_texts_by_screen": {"echo_terminal_live": rows},
                "passive_overlay_row_seqs_by_screen": {
                    "echo_terminal_live": row_seqs},
                "overlay_screens": ["echo_terminal_live"],
                "overlay_generations": {"echo_terminal_live": "9"},
                "overlay_retained_screens": ["echo_terminal_live"],
            }

        initial = SimpleNamespace(events=[
            {"type": "narration", "text": "before", "_seq": 99},
            snapshot(100, ["..."], [100], ["..."]),
        ])
        current = SimpleNamespace(events=[
            {"type": "narration", "text": "after", "_seq": 103},
            snapshot(
                102,
                ["...", "PERHAPS THAT IS THE BRAVER CHOICE.", "I BUILT AURORA."],
                [100, 101, 102],
                ["I BUILT AURORA."],
            ),
        ])

        _book_drained_overlay_events(ctx, initial)
        deliveries = _book_drained_overlay_events(ctx, current)

        assert [record["text"] for record in deliveries] == [
            "PERHAPS THAT IS THE BRAVER CHOICE.",
            "I BUILT AURORA.",
        ]
        assert [record["_bridge_seq"] for record in deliveries] == [101, 102]
        assert [event.get("_seq") for event in current.events] == [101, 102, 103]
        assert [
            event.get("texts", [event.get("text")])[0]
            for event in current.events
        ] == [
            "PERHAPS THAT IS THE BRAVER CHOICE.",
            "I BUILT AURORA.",
            "after",
        ]

        delayed_original = SimpleNamespace(events=[snapshot(
            101,
            ["...", "PERHAPS THAT IS THE BRAVER CHOICE."],
            [100, 101],
            ["PERHAPS THAT IS THE BRAVER CHOICE."],
        )])
        assert _book_drained_overlay_events(ctx, delayed_original) == []

    def test_skipped_row_recovery_survives_an_unrelated_contributor_change(self):
        from types import SimpleNamespace
        from vnflight.handlers import (
            HandlerContext, _book_drained_overlay_events)

        ctx = HandlerContext(client=MockClient())
        initial = {
            "type": "screen_content",
            "_seq": 100,
            "_source_id": "shim-a",
            "_source_seq": 100,
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": ["BASE"],
            "overlay_texts": ["BASE"],
            "overlay_texts_by_screen": {"terminal": ["BASE"]},
            "passive_overlay_row_seqs_by_screen": {"terminal": [100]},
            "overlay_screens": ["terminal"],
            "overlay_generations": {"terminal": "1"},
        }
        changed = {
            **initial,
            "_seq": 102,
            "_source_seq": 102,
            "passive_overlay_delta": ["NOW"],
            "overlay_texts": ["BASE", "MISSED", "NOW", "HUD"],
            "overlay_texts_by_screen": {
                "terminal": ["BASE", "MISSED", "NOW"],
                "hud": ["HUD"],
            },
            "passive_overlay_row_seqs_by_screen": {
                "terminal": [100, 101, 102], "hud": [102],
            },
            "overlay_screens": ["terminal", "hud"],
            "overlay_generations": {"terminal": "1", "hud": "7"},
        }
        _book_drained_overlay_events(
            ctx, SimpleNamespace(events=[dict(initial)]))
        current = SimpleNamespace(events=[
            {"type": "narration", "text": "after", "_seq": 103},
            changed,
        ])

        deliveries = _book_drained_overlay_events(ctx, current)

        assert [record["text"] for record in deliveries] == ["MISSED", "NOW"]
        assert [record["_bridge_seq"] for record in deliveries] == [101, 102]

    def test_replayed_bridge_delta_is_booked_once_across_settle_reads(self):
        from types import SimpleNamespace
        from vnflight.handlers import (
            HandlerContext, _book_drained_overlay_events)

        ctx = HandlerContext(client=MockClient())
        event = {
            "type": "screen_content",
            "_seq": 42,
            "_source_id": "shim-a",
            "_source_seq": 17,
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": ["SAME", "SAME"],
            "overlay_texts": ["SAME", "SAME"],
            "overlay_texts_by_screen": {"terminal": ["SAME", "SAME"]},
            "overlay_screens": ["terminal"],
            "overlay_generations": {"terminal": "3"},
        }
        first = SimpleNamespace(events=[
            {"type": "narration", "text": "before"}, dict(event),
        ])
        replay = SimpleNamespace(events=[
            {"type": "narration", "text": "after"}, dict(event),
        ])

        first_deliveries = _book_drained_overlay_events(ctx, first)
        replay_deliveries = _book_drained_overlay_events(ctx, replay)

        assert [record["text"] for record in first_deliveries] == [
            "SAME", "SAME",
        ]
        assert replay_deliveries == []
        assert [event["type"] for event in replay.events] == ["narration"]

    def test_stale_lifecycle_batch_does_not_reset_overlay_receipts(self):
        from types import SimpleNamespace
        from vnflight.handlers import (
            HandlerContext, _book_drained_overlay_events)

        ctx = HandlerContext(client=MockClient())
        row = {
            "type": "screen_content",
            "_seq": 72,
            "_source_id": "shim-a",
            "_source_seq": 72,
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": ["ARIA ONLINE"],
            "overlay_texts": ["BOOT", "ARIA ONLINE"],
            "overlay_texts_by_screen": {
                "terminal": ["BOOT", "ARIA ONLINE"],
            },
            "overlay_screens": ["terminal"],
            "overlay_generations": {"terminal": "1"},
        }
        first = SimpleNamespace(events=[
            {"type": "narration", "text": "before", "_seq": 71},
            dict(row),
        ])
        delayed_ordinary_batch = SimpleNamespace(events=[
            {"type": "game_started", "_seq": 2},
            dict(row),
            {
                **row,
                "_seq": 84,
                "_source_seq": 84,
                "passive_overlay_delta": ["PRIMARY ONLINE"],
                "overlay_texts": ["BOOT", "ARIA ONLINE", "PRIMARY ONLINE"],
                "overlay_texts_by_screen": {
                    "terminal": ["BOOT", "ARIA ONLINE", "PRIMARY ONLINE"],
                },
            },
        ])

        first_deliveries = _book_drained_overlay_events(ctx, first)
        later_deliveries = _book_drained_overlay_events(
            ctx, delayed_ordinary_batch)

        assert [record["text"] for record in first_deliveries] == [
            "ARIA ONLINE",
        ]
        assert later_deliveries == []
        assert [
            record["text"] for record in ctx.overlay.pending_deliveries
        ] == [
            "PRIMARY ONLINE",
        ]

    def test_latest_screen_and_drain_share_durable_overlay_identity(self):
        from types import SimpleNamespace
        from vnflight.handlers import (
            HandlerContext, _book_drained_overlay_events,
            _merge_passive_overlay_text)

        ctx = HandlerContext(client=MockClient())
        snapshot = {
            "type": "screen_content",
            "_seq": 84,
            "_source_id": "shim-a",
            "_source_seq": 84,
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": ["PRIMARY ONLINE"],
            "overlay_texts": ["BOOT", "PRIMARY ONLINE"],
            "overlay_texts_by_screen": {
                "terminal": ["BOOT", "PRIMARY ONLINE"],
            },
            "overlay_screens": ["terminal"],
            "overlay_generations": {"terminal": "1"},
        }
        current_output: dict = {}
        _merge_passive_overlay_text(ctx, current_output, dict(snapshot))
        ctx.client._state_poll_serial = 1
        _merge_passive_overlay_text(
            ctx, current_output, screen=None, sample_live=False)
        drained = SimpleNamespace(events=[
            {"type": "narration", "text": "after", "_seq": 85},
            dict(snapshot),
        ])

        replay = _book_drained_overlay_events(ctx, drained)

        assert current_output["screen_text"] == "PRIMARY ONLINE"
        assert current_output["_overlay_deliveries"][0]["id"] == -840001
        assert replay == []

    def test_late_observed_overlay_delta_uses_original_bridge_chronology(self):
        from vnflight.handlers import (
            HandlerContext, _merge_passive_overlay_text,
            render_tool_result_text)

        ctx = HandlerContext(client=MockClient())
        out = {
            "text": "Before the terminal.\nAfter the terminal.",
            "_story_render_sections": [
                {
                    "channel": "text",
                    "text": "Before the terminal.",
                    "occurrence_ids": ["before"],
                    "_bridge_seq": 400,
                },
                {
                    "channel": "text",
                    "text": "After the terminal.",
                    "occurrence_ids": ["after"],
                    "_bridge_seq": 500,
                },
            ],
        }
        late_snapshot = {
            "type": "screen_content",
            "_seq": 450,
            "_source_id": "shim-a",
            "_source_seq": 450,
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": ["IT IS FROM WHEN."],
            "overlay_texts": ["IT IS FROM WHEN."],
            "overlay_texts_by_screen": {
                "echo_terminal_live": ["IT IS FROM WHEN."],
            },
            "overlay_screens": ["echo_terminal_live"],
            "overlay_generations": {"echo_terminal_live": "3"},
            "overlay_retained_screens": ["echo_terminal_live"],
        }

        _merge_passive_overlay_text(ctx, out, late_snapshot)
        ctx.client._state_poll_serial = 1
        _merge_passive_overlay_text(
            ctx, out, screen=None, sample_live=False)

        assert render_tool_result_text(out).splitlines() == [
            "Before the terminal.",
            "",
            "IT IS FROM WHEN.",
            "",
            "After the terminal.",
        ]

    def test_buffered_durable_rows_render_by_bridge_sequence(self):
        from vnflight.handlers import (
            HandlerContext, _merge_passive_overlay_text,
            render_tool_result_text)

        ctx = HandlerContext(client=MockClient())
        # Scoped and ordinary reads can complete in this order even though
        # the durable events occurred in the opposite order.
        ctx.overlay.pending_deliveries = [
            {"id": -300001, "text": "LATER", "_bridge_seq": 30},
            {"id": -100001, "text": "EARLIER", "_bridge_seq": 10},
        ]
        out: dict = {}

        _merge_passive_overlay_text(ctx, out, screen={})

        assert render_tool_result_text(out) == "EARLIER\nLATER"
        assert [
            record["text"] for record in out["_overlay_deliveries"]
        ] == ["EARLIER", "LATER"]

    def test_durable_delta_confirms_latest_screen_lookahead_without_replay(self):
        from types import SimpleNamespace
        from vnflight.format import build_wait_data, format_wait_text
        from vnflight.handlers import (
            HandlerContext,
            _book_drained_overlay_events,
            _merge_passive_overlay_text,
            _merge_newer_render,
            render_tool_result_text,
        )

        ctx = HandlerContext(client=MockClient())
        latest_screen = {
            "overlay_texts": ["CALIBRATING", "PERSONNEL: 2"],
            "overlay_texts_by_screen": {
                "terminal": ["CALIBRATING", "PERSONNEL: 2"],
            },
            "overlay_screens": ["terminal"],
            "overlay_generations": {"terminal": "1"},
            "overlay_retained_screens": ["terminal"],
        }
        first: dict = {}
        _merge_passive_overlay_text(ctx, first, latest_screen)

        durable = {
            **latest_screen,
            "type": "screen_content",
            "_seq": 20,
            "_source_id": "shim-a",
            "_source_seq": 20,
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": ["CALIBRATING", "PERSONNEL: 2"],
        }
        drained = SimpleNamespace(events=[
            durable,
            {"type": "narration", "text": "The cursor blinks.", "_seq": 21},
        ])

        assert _book_drained_overlay_events(ctx, drained) == []
        followup = format_wait_text(build_wait_data(drained.events))
        _merge_newer_render(first, followup, keep_story=True)

        rendered = render_tool_result_text(first)
        assert rendered.count("CALIBRATING") == 1
        assert rendered.count("PERSONNEL: 2") == 1
        assert rendered.endswith("The cursor blinks.")

    def test_latest_screen_rows_keep_bridge_position_across_promotion(self):
        from vnflight.handlers import (
            HandlerContext,
            _merge_passive_overlay_text,
            _merge_newer_render,
            render_tool_result_text,
        )

        ctx = HandlerContext(client=MockClient())
        first: dict = {}
        _merge_passive_overlay_text(ctx, first, {
            "_seq": 20,
            "overlay_texts": ["SYSTEM BOOT... OK"],
            "overlay_texts_by_screen": {
                "terminal": ["SYSTEM BOOT... OK"],
            },
            "overlay_screens": ["terminal"],
            "overlay_generations": {"terminal": "1"},
        })
        ctx.client.cursor = 20
        _merge_passive_overlay_text(
            ctx, first, screen=None, sample_live=False)
        followup = {
            "text": "The cursor blinks.",
            "_story_render_sections": [{
                "channel": "text",
                "text": "The cursor blinks.",
                "occurrence_ids": ["cursor"],
                "_bridge_seq": 30,
            }],
        }

        _merge_newer_render(first, followup, keep_story=True)

        assert first["_overlay_deliveries"][0]["_bridge_seq"] == 20
        assert render_tool_result_text(first).splitlines() == [
            "SYSTEM BOOT... OK",
            "",
            "The cursor blinks.",
        ]

    def test_latest_screen_row_waits_for_ordinary_cursor(self):
        """Live overlay look-ahead must not jump a story gap.

        Sequence test: the cursor is moved by real ``BridgeClient.poll()``
        reads against a scripted bridge, never by assignment, so the fence
        is decided against a cursor the production poll actually produced.
        """
        from vnflight.handlers import (
            HandlerContext,
            _book_drained_overlay_events,
            _merge_passive_overlay_text,
            render_tool_result_text,
        )

        client = ScriptedBridgeClient()
        client.push_events({
            "type": "narration",
            "text": "The cursor blinks.",
            "_seq": 120,
        })
        assert [event["_seq"] for event in client.poll(timeout=0)] == [120]
        assert client.cursor == 120
        ctx = HandlerContext(client=client)
        screen = {
            "_seq": 140,
            "_source_id": "game-a",
            "_source_seq": 140,
            "overlay_texts": [
                ">> SIGNAL DOES NOT MATCH ANY KNOWN SOURCE <<",
            ],
            "overlay_texts_by_screen": {"terminal": [
                ">> SIGNAL DOES NOT MATCH ANY KNOWN SOURCE <<",
            ]},
            "overlay_screens": ["terminal"],
            "overlay_generations": {"terminal": "2"},
            "passive_overlay_row_seqs": [140],
            "passive_overlay_row_seqs_by_screen": {
                "terminal": [140],
            },
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": [
                ">> SIGNAL DOES NOT MATCH ANY KNOWN SOURCE <<",
            ],
        }

        early: dict = {}
        _merge_passive_overlay_text(ctx, early, screen)

        assert render_tool_result_text(early) == "(no new events)"
        assert [
            record["text"] for record in ctx.overlay.pending_deliveries
        ] == [">> SIGNAL DOES NOT MATCH ANY KNOWN SOURCE <<"]

        durable = {
            **screen,
            "type": "screen_content",
        }
        client.push_events(durable)
        drained = client.poll(timeout=0)
        assert [event["_seq"] for event in drained] == [140]
        assert client.cursor == 140
        assert _book_drained_overlay_events(
            ctx, MockWaitResult(events=drained)) == []
        ctx.overlay.timeline_source_sequences["game-a"] = 140
        caught_up: dict = {}
        _merge_passive_overlay_text(
            ctx, caught_up, screen=None, sample_live=False)

        assert render_tool_result_text(caught_up) == (
            ">> SIGNAL DOES NOT MATCH ANY KNOWN SOURCE <<"
        )
        assert ctx.overlay.pending_deliveries == []

        replay = MockWaitResult(events=[dict(durable)])
        assert _book_drained_overlay_events(ctx, replay) == []
        repeated: dict = {}
        _merge_passive_overlay_text(
            ctx, repeated, screen=None, sample_live=False)
        assert render_tool_result_text(repeated) == "(no new events)"

    def test_latest_screen_row_waits_at_zero_cursor(self):
        """A fresh timeline has no established presentation frontier."""
        from vnflight.handlers import (
            HandlerContext,
            _merge_passive_overlay_text,
            render_tool_result_text,
        )

        client = MockClient()
        client.cursor = 0
        ctx = HandlerContext(client=client)
        screen = {
            "_seq": 14,
            "_source_id": "game-a",
            "_source_seq": 14,
            "overlay_texts": ["SYSTEM BOOT... OK"],
            "overlay_texts_by_screen": {"terminal": ["SYSTEM BOOT... OK"]},
            "overlay_screens": ["terminal"],
            "overlay_generations": {"terminal": "1"},
            "passive_overlay_row_seqs": [14],
            "passive_overlay_row_seqs_by_screen": {"terminal": [14]},
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": ["SYSTEM BOOT... OK"],
        }

        early: dict = {}
        _merge_passive_overlay_text(ctx, early, screen)
        assert render_tool_result_text(early) == "(no new events)"
        assert len(ctx.overlay.pending_deliveries) == 1

        client.cursor = 14
        ctx.overlay.timeline_source_sequences["game-a"] = 14
        caught_up: dict = {}
        _merge_passive_overlay_text(
            ctx, caught_up, screen=None, sample_live=False)
        assert render_tool_result_text(caught_up) == "SYSTEM BOOT... OK"

    def test_latest_screen_row_waits_for_prefetched_story(self):
        """The fetch cursor may lead narration parked for a visible wait.

        Sequence test: the prefetch stash is produced by the real
        ``ordinary_action_id`` fence inside ``BridgeClient.poll()`` — a row
        owned by another action is retained, not delivered — and it is
        drained by a real scoped poll.  Nothing about the stash is assigned.
        """
        from vnflight.handlers import (
            HandlerContext,
            _merge_passive_overlay_text,
            render_tool_result_text,
        )

        client = ScriptedBridgeClient()
        client.push_events({
            "type": "narration",
            "text": "Another night at the end of the world.",
            "action_id": 22,
            "_seq": 130,
        })
        # An ordinary poll scoped to a different action fences the foreign
        # row into the prefetch stash instead of delivering it.
        assert client.poll(timeout=0, ordinary_action_id=11) == []
        assert client._last_poll_foreign_action_boundary is True
        assert [
            event["_seq"] for event in client._prefetched_events
        ] == [130]
        ctx = HandlerContext(client=client)
        screen = {
            "_seq": 140,
            "_source_id": "game-a",
            "_source_seq": 140,
            "overlay_texts": [
                ">> SIGNAL DOES NOT MATCH ANY KNOWN SOURCE <<",
            ],
            "overlay_texts_by_screen": {"terminal": [
                ">> SIGNAL DOES NOT MATCH ANY KNOWN SOURCE <<",
            ]},
            "overlay_screens": ["terminal"],
            "overlay_generations": {"terminal": "2"},
            "passive_overlay_row_seqs": [140],
            "passive_overlay_row_seqs_by_screen": {"terminal": [140]},
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": [
                ">> SIGNAL DOES NOT MATCH ANY KNOWN SOURCE <<",
            ],
        }

        early: dict = {}
        _merge_passive_overlay_text(ctx, early, screen)
        assert render_tool_result_text(early) == "(no new events)"
        assert len(ctx.overlay.pending_deliveries) == 1

        # The panel's own durable row lands while the narration is still
        # parked.  The retained prefetch row is an ordering fence, so the
        # next ordinary poll must not even read /state to find it — and the
        # poll serial must therefore not advance into the bounded escape.
        client.push_events({**screen, "type": "screen_content"})
        state_reads = client.state_reads()
        serial = client._state_poll_serial
        assert client.poll(timeout=0, ordinary_action_id=11) == []
        assert client.state_reads() == state_reads
        assert client._state_poll_serial == serial
        still_fenced: dict = {}
        _merge_passive_overlay_text(
            ctx, still_fenced, screen=None, sample_live=False)
        assert render_tool_result_text(still_fenced) == "(no new events)"

        # The parked narration is drained by its owner, then the ordinary
        # cursor crosses the panel's durable sequence.
        assert [
            event["text"]
            for event in client.poll(timeout=0, ordinary_action_id=22)
        ] == ["Another night at the end of the world."]
        assert client._prefetched_events == []
        assert [event["_seq"] for event in client.poll(timeout=0)] == [140]
        assert client.cursor == 140
        ctx.overlay.timeline_source_sequences["game-a"] = 140
        caught_up: dict = {}
        _merge_passive_overlay_text(
            ctx, caught_up, screen=None, sample_live=False)
        assert render_tool_result_text(caught_up) == (
            ">> SIGNAL DOES NOT MATCH ANY KNOWN SOURCE <<"
        )

    def test_latest_screen_row_releases_after_empty_ordinary_poll(self):
        """A missing durable event cannot leave cached output fenced forever.

        Sequence test for the poll-serial escape: the serial is advanced only
        by a real ``BridgeClient.poll()`` that got a 200 from the scripted
        bridge, so the escape is exercised by the same event that produces it
        in production — an empty-but-successful ``/state`` read.
        """
        from vnflight.handlers import (
            HandlerContext,
            _merge_passive_overlay_text,
            render_tool_result_text,
        )

        client = ScriptedBridgeClient()
        client.push_events({
            "type": "narration",
            "text": "Cold light on the console.",
            "_seq": 120,
        })
        assert [event["_seq"] for event in client.poll(timeout=0)] == [120]
        assert client.cursor == 120
        fenced_at_serial = client._state_poll_serial
        ctx = HandlerContext(client=client)
        screen = {
            "_seq": 140,
            "_source_id": "game-a",
            "_source_seq": 140,
            "overlay_texts": ["SYSTEM BOOT... OK"],
            "overlay_texts_by_screen": {"terminal": ["SYSTEM BOOT... OK"]},
            "overlay_screens": ["terminal"],
            "overlay_generations": {"terminal": "1"},
            "passive_overlay_row_seqs": [140],
            "passive_overlay_row_seqs_by_screen": {"terminal": [140]},
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": ["SYSTEM BOOT... OK"],
        }

        early: dict = {}
        _merge_passive_overlay_text(ctx, early, screen)
        assert render_tool_result_text(early) == "(no new events)"

        # A successful later /state poll returned no transcript rows. The
        # latest-screen row is now the only remaining presentation source.
        assert client.poll(timeout=0) == []
        assert client._state_poll_serial == fenced_at_serial + 1
        assert client.cursor == 120
        recovered: dict = {}
        _merge_passive_overlay_text(
            ctx, recovered, screen=None, sample_live=False)
        assert render_tool_result_text(recovered) == "SYSTEM BOOT... OK"

    def test_internal_act_poll_releases_overlay_only_at_public_boundary(
        self, monkeypatch,
    ):
        """A boot overlay row fenced during Start is released at
        Start's own public boundary in bridge order, never split across calls.

        Sequence test: the internal settle poll is a real
        ``BridgeClient.poll()`` against a scripted bridge, so the poll serial
        that would otherwise release the row advances for the production
        reason (a successful empty ``/state``), inside the owner's own
        invocation.
        """
        from vnflight import presentation_lane
        from vnflight import handlers

        client = ScriptedBridgeClient()
        client.push_events({
            "type": "narration",
            "text": "Elara reaches for the console.",
            "_seq": 120,
        })
        assert [event["_seq"] for event in client.poll(timeout=0)] == [120]
        assert client.cursor == 120
        ctx = handlers.HandlerContext(client=client)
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

        def settle_same_act(call_ctx, _params):
            early = {}
            handlers._merge_passive_overlay_text(call_ctx, early, screen)
            assert handlers.render_tool_result_text(early) == "(no new events)"
            serial = client._state_poll_serial
            assert client.poll(timeout=0) == []
            assert client._state_poll_serial == serial + 1
            internal_followup = {}
            handlers._merge_passive_overlay_text(
                call_ctx, internal_followup, screen=None, sample_live=False)
            assert handlers.render_tool_result_text(internal_followup) == (
                "(no new events)"
            )
            internal_followup = {
                "text": "Elara's hands are already moving.",
                "_story_render_sections": [{
                    "channel": "text",
                    "text": "Elara's hands are already moving.",
                    "occurrence_ids": ["narration-150"],
                    "_bridge_seq": 150,
                }],
            }
            return internal_followup

        def next_public_wait(call_ctx, _params):
            recovered = {}
            handlers._merge_passive_overlay_text(
                call_ctx, recovered, screen=None, sample_live=False)
            return recovered

        monkeypatch.setitem(
            handlers._HANDLERS, "_test_settle_same_act", settle_same_act)
        monkeypatch.setitem(
            handlers._HANDLERS, "_test_next_public_wait", next_public_wait)
        monkeypatch.setattr(
            presentation_lane,
            "_PRESENTATION_RESULT_TOOLS",
            presentation_lane._PRESENTATION_RESULT_TOOLS | {
                "_test_settle_same_act", "_test_next_public_wait",
            },
        )
        monkeypatch.setattr(
            presentation_lane,
            "_OVERLAY_PRESENTATION_RESULT_TOOLS",
            presentation_lane._OVERLAY_PRESENTATION_RESULT_TOOLS | {
                "_test_settle_same_act", "_test_next_public_wait",
            },
        )

        same_act = handlers.handle_tool(ctx, "_test_settle_same_act", {})
        assert handlers.render_tool_result_text(same_act).splitlines() == [
            "Deep field sensors: CALIBRATING...",
            "",
            "Elara's hands are already moving.",
        ]
        assert ctx.overlay.pending_deliveries == []

        later = handlers.handle_tool(ctx, "_test_next_public_wait", {})
        assert handlers.render_tool_result_text(later) == "(no new events)"
        assert ctx.overlay.pending_deliveries == []

    def test_expired_deadline_still_flushes_booked_overlay_rows(self):
        """A result deadline may stop I/O, never ledger presentation."""
        import time
        from vnflight.handlers import (
            HandlerContext,
            _merge_passive_overlay_text,
            render_tool_result_text,
        )

        ctx = HandlerContext(client=MockClient())
        ctx.overlay.pending_deliveries = [{
            "id": 1,
            "text": "[ARIA>] I recommend isolating the hydrogen line.",
            "_bridge_seq": 20,
        }]
        out = {
            "text": "Elara's hands are already moving.",
            "_story_render_sections": [{
                "channel": "text",
                "text": "Elara's hands are already moving.",
                "occurrence_ids": ["narration-30"],
                "_bridge_seq": 30,
            }],
        }

        _merge_passive_overlay_text(
            ctx,
            out,
            deadline=time.monotonic() - 1.0,
        )

        assert render_tool_result_text(out).splitlines() == [
            "[ARIA>] I recommend isolating the hydrogen line.",
            "",
            "Elara's hands are already moving.",
        ]
        assert ctx.overlay.pending_deliveries == []

    def test_pending_cap_releases_evicted_durable_receipt(self, monkeypatch):
        from vnflight import overlay_presentation
        from vnflight import handlers

        ctx = handlers.HandlerContext(client=MockClient())
        first = ("source", "10", 0)
        second = ("source", "11", 0)
        ctx.overlay.durable_receipts = {first: None, second: None}
        from vnflight import overlay_presentation
        monkeypatch.setattr(
            overlay_presentation, "_OVERLAY_PENDING_DELIVERY_LIMIT", 1)

        overlay_presentation._hold_passive_overlay_deliveries(ctx, [
            {"id": 1, "text": "first", "_durable_receipt": first},
            {"id": 2, "text": "second", "_durable_receipt": second},
        ])

        assert ctx.overlay.pending_deliveries == [
            {"id": 2, "text": "second", "_durable_receipt": second},
        ]
        assert first not in ctx.overlay.durable_receipts
        assert second in ctx.overlay.durable_receipts

    def test_pending_eviction_allows_provisional_row_durable_replay(
        self, monkeypatch,
    ):
        from vnflight import overlay_presentation
        from vnflight import handlers

        client = MockClient()
        client.cursor = 5
        ctx = handlers.HandlerContext(client=client)
        from vnflight import overlay_presentation
        monkeypatch.setattr(
            overlay_presentation, "_OVERLAY_PENDING_DELIVERY_LIMIT", 0)
        legacy = {
            "_seq": 12,
            "_source_id": "source",
            "_source_seq": 12,
            "overlay_texts": ["same"],
            "passive_overlay_row_seqs": [12],
            "passive_overlay_snapshot": True,
        }

        handlers._merge_passive_overlay_text(ctx, {}, legacy)
        assert ctx.overlay.pending_deliveries == []
        assert ctx.overlay.provisional_deliveries == []

        durable = overlay_presentation._book_durable_passive_overlay_delta(ctx, {
            **legacy,
            "passive_overlay_delta": ["same"],
        })
        assert [record["text"] for record in durable] == ["same"]

    def test_pending_eviction_allows_recovered_row_durable_replay(
        self, monkeypatch,
    ):
        from vnflight import overlay_presentation
        from vnflight import handlers

        ctx = handlers.HandlerContext(client=MockClient())
        recovered = (12, "same", 0)
        ctx.overlay.recovered_occurrences = {recovered: None}
        from vnflight import overlay_presentation
        monkeypatch.setattr(
            overlay_presentation, "_OVERLAY_PENDING_DELIVERY_LIMIT", 0)

        overlay_presentation._hold_passive_overlay_deliveries(ctx, [{
            "id": 7,
            "text": "same",
            "_bridge_seq": 12,
            "_recovered_occurrence": recovered,
        }])

        assert ctx.overlay.recovered_occurrences == {}
        durable = overlay_presentation._book_durable_passive_overlay_delta(ctx, {
            "_seq": 12,
            "_source_id": "source",
            "_source_seq": 12,
            "overlay_texts": ["same"],
            "passive_overlay_row_seqs": [12],
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": ["same"],
        })
        assert [record["text"] for record in durable] == ["same"]

    def test_durable_reconciliation_transfers_receipt_to_pending_row(
        self, monkeypatch,
    ):
        from vnflight import overlay_presentation
        from vnflight import handlers

        ctx = handlers.HandlerContext(client=MockClient())
        ctx.overlay.pending_deliveries = [{
            "id": 1, "text": "same", "_bridge_seq": 12,
        }]
        ctx.overlay.provisional_deliveries = [{
            "id": 1,
            "text": "same",
            "screen_key": ("terminal",),
            "_bridge_seq": 12,
        }]
        screen = {
            "_seq": 12,
            "_source_id": "source",
            "_source_seq": 12,
            "overlay_texts": ["same"],
            "overlay_screens": ["terminal"],
            "passive_overlay_row_seqs": [12],
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": ["same"],
        }

        assert overlay_presentation._book_durable_passive_overlay_delta(ctx, screen) == []
        receipt = ("source", "12", 0)
        assert ctx.overlay.pending_deliveries[0][
            "_durable_receipt"] == receipt

        from vnflight import overlay_presentation
        monkeypatch.setattr(
            overlay_presentation, "_OVERLAY_PENDING_DELIVERY_LIMIT", 1)
        overlay_presentation._hold_passive_overlay_deliveries(
            ctx, [{"id": 2, "text": "newer"}])
        assert receipt not in ctx.overlay.durable_receipts

        replay = overlay_presentation._book_durable_passive_overlay_delta(ctx, screen)
        assert [record["text"] for record in replay] == ["same"]

    def test_provisional_trim_preserves_pending_reconciliation_owner(self):
        from vnflight import overlay_presentation
        from vnflight import handlers

        ctx = handlers.HandlerContext(client=MockClient())
        ctx.overlay.pending_deliveries = [{
            "id": 1, "text": "same", "_bridge_seq": 12,
        }]
        ctx.overlay.provisional_deliveries = [{
            "id": 1,
            "text": "same",
            "screen_key": ("terminal",),
            "_bridge_seq": 12,
        }]
        ctx.overlay.delivery_serial = 1
        overlay_presentation._remember_provisional_overlay_deliveries(
            ctx,
            [
                {"id": index, "text": "row {}".format(index)}
                for index in range(2, 503)
            ],
            {"overlay_screens": ["terminal"]},
        )

        assert any(
            record.get("id") == 1
            for record in ctx.overlay.provisional_deliveries
        )
        durable = overlay_presentation._book_durable_passive_overlay_delta(ctx, {
            "_seq": 12,
            "_source_id": "source",
            "_source_seq": 12,
            "overlay_texts": ["same"],
            "overlay_screens": ["terminal"],
            "passive_overlay_row_seqs": [12],
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": ["same"],
        })
        assert durable == []

    def test_full_pending_cap_preserves_incoming_provisional_owner(
        self, monkeypatch,
    ):
        from vnflight import overlay_presentation
        from vnflight import handlers

        ctx = handlers.HandlerContext(client=MockClient())
        ctx.overlay.pending_deliveries = [
            {"id": index, "text": "row {}".format(index)}
            for index in range(1, 501)
        ]
        ctx.overlay.provisional_deliveries = [
            {
                "id": index,
                "text": "row {}".format(index),
                "screen_key": ("terminal",),
                "_bridge_seq": index,
            }
            for index in range(1, 501)
        ]
        incoming = {"id": 501, "text": "new", "_bridge_seq": 501}

        overlay_presentation._remember_provisional_overlay_deliveries(
            ctx, [incoming], {"overlay_screens": ["terminal"]})
        assert any(
            record.get("id") == 501
            for record in ctx.overlay.provisional_deliveries
        )
        overlay_presentation._hold_passive_overlay_deliveries(ctx, [incoming])

        assert len(ctx.overlay.pending_deliveries) == 500
        assert len(ctx.overlay.provisional_deliveries) == 500
        assert ctx.overlay.pending_deliveries[-1]["id"] == 501
        assert all(
            record.get("id") != 1
            for record in ctx.overlay.provisional_deliveries
        )

        durable = overlay_presentation._book_durable_passive_overlay_delta(ctx, {
            "_seq": 501,
            "_source_id": "source",
            "_source_seq": 501,
            "overlay_texts": ["new"],
            "overlay_screens": ["terminal"],
            "passive_overlay_row_seqs": [501],
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": ["new"],
        })
        assert durable == []
        assert ctx.overlay.pending_deliveries[-1][
            "_durable_receipt"] == ("source", "501", 0)

    def test_full_pending_cap_retains_recent_delivered_provisional_marker(self):
        from vnflight import overlay_presentation
        from vnflight import handlers

        ctx = handlers.HandlerContext(client=MockClient())
        ctx.overlay.pending_deliveries = [
            {"id": index, "text": "row {}".format(index)}
            for index in range(1, 501)
        ]
        ctx.overlay.provisional_deliveries = [
            {
                "id": index,
                "text": "row {}".format(index),
                "screen_key": ("terminal",),
                "_bridge_seq": index,
            }
            for index in range(1, 501)
        ]

        for index in (501, 502):
            overlay_presentation._remember_provisional_overlay_deliveries(
                ctx,
                [{
                    "id": index,
                    "text": "new{}".format(index),
                    "_bridge_seq": index,
                }],
                {"overlay_screens": ["terminal"]},
            )
            overlay_presentation._trim_provisional_overlay_ownership(ctx)

        assert any(
            record.get("id") == 501
            for record in ctx.overlay.provisional_deliveries
        )
        durable = overlay_presentation._book_durable_passive_overlay_delta(ctx, {
            "_seq": 501,
            "_source_id": "source",
            "_source_seq": 501,
            "overlay_texts": ["new501"],
            "overlay_screens": ["terminal"],
            "passive_overlay_row_seqs": [501],
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": ["new501"],
        })
        assert durable == []

    def test_rendered_provisional_batch_is_bounded_beside_pending_owners(self):
        from vnflight import overlay_presentation
        from vnflight import handlers

        ctx = handlers.HandlerContext(client=MockClient())
        ctx.overlay.pending_deliveries = [
            {"id": index, "text": "pending"}
            for index in range(1, 501)
        ]
        ctx.overlay.provisional_deliveries = [
            {"id": index, "text": "pending"}
            for index in range(1, 501)
        ]
        incoming = [
            {"id": index, "text": "new"}
            for index in range(501, 1501)
        ]

        overlay_presentation._remember_provisional_overlay_deliveries(
            ctx, incoming, {"overlay_screens": ["terminal"]})
        overlay_presentation._trim_provisional_overlay_ownership(ctx)

        assert len(ctx.overlay.provisional_deliveries) == 1000
        assert ctx.overlay.provisional_deliveries[:500] == [
            {"id": index, "text": "pending"}
            for index in range(1, 501)
        ]
        assert ctx.overlay.provisional_deliveries[500]["id"] == 1001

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
        monkeypatch.setattr(handlers, "_get_screen", lambda *_args, **_kwargs: None)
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
        monkeypatch.setattr(handlers, "_get_screen", lambda *_args, **_kwargs: None)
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
        monkeypatch.setattr(handlers, "_get_screen", lambda *_args, **_kwargs: None)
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
        monkeypatch.setattr(handlers, "_get_screen", lambda *_args, **_kwargs: None)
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
        monkeypatch.setattr(handlers, "_get_screen", lambda *_args, **_kwargs: None)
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
        monkeypatch.setattr(handlers, "_get_screen", lambda *_args, **_kwargs: None)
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
