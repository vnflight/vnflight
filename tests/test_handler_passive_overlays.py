"""Passive-overlay scrollback, transcript rescue, durable snapshot, and pending-cap handler tests."""

from credential_helpers import bound_act_command, scripted_credential
import time
from host_spec_helpers import MockClient, MockWaitResult, ScriptedBridgeClient
from handler_suite_helpers import (
    client,
    ctx,
)
from handler_suite_helpers import ECHO_TERMINAL_ROWS, _passive_terminal_screen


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
        from vnflight import overlay_presentation, wait_handlers
        monkeypatch.setattr(wait_handlers, "_get_screen", lambda *_a, **_k: None)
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
        from vnflight import overlay_presentation, wait_handlers
        monkeypatch.setattr(wait_handlers, "_get_screen", lambda *_a, **_k: None)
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
