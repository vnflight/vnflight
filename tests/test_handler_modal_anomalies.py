"""Cross-channel overlay drain, modal-overlay presentation, panel-opening act, and anomaly-visibility handler tests."""

from vnflight import act_handlers as _act_handlers, act_settle_handlers as _act_settle_handlers
import time
import pytest
from host_spec_helpers import MockClient, MockWaitResult, ScriptedBridgeClient
from handler_suite_helpers import (
    _menu_state,
    client,
    ctx,
    mock_credential_session,
)


def test_settle_keeps_scoped_transaction_after_plain_story_promotion(
    monkeypatch,
):
    """A later ordinary story wait must not revive a settled transaction."""
    from vnflight import handlers

    client = MockClient()
    ctx = handlers.HandlerContext(client=client)
    scoped = {
        "text": "The opening begins.",
        "transaction": {
            "action_nonce": "start-2",
            "transaction_state": "settled",
            "pending": False,
        },
        "_data": {"transaction": {
            "action_nonce": "start-2",
            "transaction_state": "settled",
            "pending": False,
        }},
    }

    plain = {"text": "The opening continues.", "_data": {}}
    monkeypatch.setattr(_act_settle_handlers, "handle_wait", lambda *_a, **_k: dict(scoped))

    def promote_plain(_ctx, result, _params, _wait_result, _settle=None):
        handlers._merge_newer_render(result, dict(plain), keep_story=True)
        return dict(plain)

    monkeypatch.setattr(
        _act_settle_handlers, "_drain_story_entry_wait_after_action", promote_plain)
    monkeypatch.setattr(
        _act_settle_handlers, "_drain_story_gap_after_choice_action",
        lambda _ctx, _result, _params, wait_result, _settle=None: wait_result,
    )

    result = {
        "ok": True,
        "success": True,
        "action_nonce": "start-2",
        "transaction_state": "accepted",
        "resolved_as": "button",
    }
    handlers._settle_wait_after_action(
        ctx,
        result,
        {"action_nonce": "start-2", "timeout": 1},
        button_context=True,
        pre_state_sig=None,
        pre_rendered=None,
        pre_visible_sig=None,
        pre_pending_id=None,
        pre_was_button_only=True,
    )

    assert result["transaction_state"] == "settled"
    assert result["transaction_pending"] is False
    assert "opening begins" in result["text"]
    assert "opening continues" in result["text"]


def test_settle_binds_act_presentation_drains_to_scoped_action(monkeypatch):
    """The normal act path uses the same foreign-action fence as nonce wait."""
    from vnflight import handlers

    client = MockClient()
    ctx = handlers.HandlerContext(client=client)
    scoped = {
        "text": "The action settles.",
        "transaction": {
            "action_nonce": "act-owned",
            "action_id": 33,
            "transaction_state": "settled",
            "pending": False,
        },
        "_data": {"transaction": {
            "action_nonce": "act-owned",
            "action_id": 33,
            "transaction_state": "settled",
            "pending": False,
        }},
    }
    monkeypatch.setattr(
        _act_settle_handlers, "handle_wait", lambda *_a, **_k: dict(scoped))
    drain_params = []

    def capture_drain(_ctx, _result, params, wait_result, _settle=None):
        drain_params.append(dict(params))
        return wait_result

    monkeypatch.setattr(
        _act_settle_handlers, "_drain_story_entry_wait_after_action", capture_drain)
    monkeypatch.setattr(
        _act_settle_handlers, "_drain_story_gap_after_choice_action", capture_drain)
    result = {
        "ok": True,
        "success": True,
        "action_nonce": "act-owned",
        "transaction_state": "accepted",
        "resolved_as": "choice",
    }

    handlers._settle_wait_after_action(
        ctx,
        result,
        {"action_nonce": "act-owned", "timeout": 1},
        button_context=False,
        pre_state_sig=None,
        pre_rendered=None,
        pre_visible_sig=None,
        pre_pending_id=None,
        pre_was_button_only=False,
    )

    assert len(drain_params) == 2
    for params in drain_params:
        assert params["_ordinary_only"] is True
        assert params["_ordinary_action_id"] == 33
        assert params["_allow_empty_story_tail"] is True
        assert params["_allow_derived_terminal_tail"] is True


def test_snapshot_equivalence_survives_id_provenance_flip(ctx):
    """The same menu re-registered with different id FORMS must compare
    equal: live logs show '1','2','3' (menu pipeline) flipping to
    '_focus_list:<label>' (focus-list scrape) on identical menus with
    identical Return values — the volatile id blinded the gate."""
    from vnflight.client import (
        actionable_state_snapshot, actionable_snapshots_equivalent)

    def state(ids):
        return {
            "pending_request": {"type": "choice_request", "id": "req-x",
                                "choices": ["A", "B"]},
            "game_state": {"interactions": [
                {"id": ids[0], "source": "choice", "type": "choice",
                 "index": 1, "display_label": "A",
                 "action_strs": ["Return value=a"]},
                {"id": ids[1], "source": "choice", "type": "choice",
                 "index": 2, "display_label": "B",
                 "action_strs": ["Return value=b"]},
            ]},
        }

    menu_pipeline = actionable_state_snapshot(state(["1", "2"]))
    focus_list = actionable_state_snapshot(
        state(["_focus_list:A", "_focus_list:B"]))
    assert actionable_snapshots_equivalent(menu_pipeline, focus_list)

    # A genuinely different resolution still fails.
    changed = state(["1", "2"])
    changed["game_state"]["interactions"][0]["action_strs"] = [
        "Return value=OTHER"]
    assert not actionable_snapshots_equivalent(
        menu_pipeline, actionable_state_snapshot(changed))


def _cross_channel_overlay_result(lines, *, attributed_callbacks):
    """Build callback rows plus the cumulative terminal snapshots mirroring them."""
    source_id = "terra-terminal"
    events = []
    panel = []
    bridge_seq = 200
    source_seq = 101
    for character, text in lines:
        rendered = f"[{character}] {text}"
        callback = {
            "type": "dialogue",
            "character": character,
            "text": text,
            "_seq": bridge_seq,
            "_source_id": source_id,
            "_source_seq": source_seq,
        }
        if attributed_callbacks:
            callback["action_id"] = 28
        events.append(callback)
        bridge_seq += 1
        source_seq += 1
        panel.append(rendered)
        events.append({
            "type": "screen_content",
            "overlay_screens": ["echo_terminal_live"],
            "overlay_texts": list(panel),
            "passive_overlay_snapshot": True,
            "passive_overlay_delta": [rendered],
            "_seq": bridge_seq,
            "_source_id": source_id,
            "_source_seq": source_seq,
            "action_id": 28,
        })
        bridge_seq += 1
        source_seq += 1
    return MockWaitResult(
        events=events,
        transaction={
            "action_id": 28,
            "_source_id": source_id,
            "_source_seq": 100,
        },
    )


@pytest.mark.parametrize("attributed_callbacks", [True, False])
def test_scoped_callback_rows_claim_terminal_mirror_occurrences(
    attributed_callbacks,
):
    """Direct acts and accepted-then-wait results render each occurrence once."""
    from vnflight.format import build_wait_data, format_wait_text
    from vnflight.handlers import HandlerContext, _book_drained_overlay_events

    lines = [
        ("elara>", "What does the Trust Protocol do?"),
        ("ECHO-7>", "THE CHAIN ACCEPTS AN OLDER MODE."),
        ("ECHO-7>", "THE COMMAND THEN LOOKS AUTHORIZED."),
        ("ECHO-7>", "MY WINDOW IS FADING."),
    ]
    result = _cross_channel_overlay_result(
        lines, attributed_callbacks=attributed_callbacks)
    ctx = HandlerContext(client=MockClient())

    deliveries = _book_drained_overlay_events(ctx, result)
    out = format_wait_text(build_wait_data(result.events))

    assert out["text"].splitlines() == [
        f"[{character}] {text}" for character, text in lines]
    assert len(deliveries) == len(lines)
    assert all(record["channel"] == "story" for record in deliveries)
    assert "screen_text" not in out


def test_cross_channel_claim_preserves_legitimate_identical_occurrences():
    """Occurrence pairing must not collapse repeated in-game dialogue."""
    from vnflight.format import build_wait_data, format_wait_text
    from vnflight.handlers import HandlerContext, _book_drained_overlay_events

    lines = [
        ("ECHO-7>", "REPEAT THIS."),
        ("ECHO-7>", "REPEAT THIS."),
    ]
    result = _cross_channel_overlay_result(lines, attributed_callbacks=False)
    ctx = HandlerContext(client=MockClient())

    deliveries = _book_drained_overlay_events(ctx, result)
    out = format_wait_text(build_wait_data(result.events))

    assert out["text"].splitlines() == [
        "[ECHO-7>] REPEAT THIS.",
        "[ECHO-7>] REPEAT THIS.",
    ]
    assert len(deliveries) == 2


def _unmirrored_callback_result(text, *, seq):
    """An act whose character callback carries no overlay row of its own."""
    return MockWaitResult(
        events=[{
            "type": "dialogue",
            "character": "ECHO-7>",
            "text": text,
            "_seq": seq,
            "_source_id": "terra-terminal",
            "_source_seq": 101,
            "action_id": 28,
        }],
        transaction={
            "action_id": 28,
            "_source_id": "terra-terminal",
            "_source_seq": 100,
        },
    )


def _live_terminal_screen(rows, *, seq, source_seq, delta):
    """A latest-screen sample of the passive terminal panel."""
    return {
        "_seq": seq,
        "_source_id": "terra-terminal",
        "_source_seq": source_seq,
        "overlay_texts": list(rows),
        "overlay_texts_by_screen": {"echo_terminal_live": list(rows)},
        "overlay_screens": ["echo_terminal_live"],
        "overlay_generations": {"echo_terminal_live": "1"},
        "passive_overlay_snapshot": True,
        "passive_overlay_delta": list(delta),
    }


@pytest.mark.parametrize("provisional", [False, True])
def test_scoped_overlay_drain_claims_held_lookahead_before_later_story(provisional):
    from types import SimpleNamespace
    from vnflight.handlers import HandlerContext, _book_drained_overlay_events, _merge_passive_overlay_text
    from vnflight.format import build_wait_data, format_wait_text

    client = MockClient()
    client.cursor = 10
    client._state_poll_serial = 1
    ctx = HandlerContext(client=client)
    line = "[ECHO-7>] THERE IS A FOURTH OPTION."
    screen = _live_terminal_screen([line], seq=20, source_seq=20, delta=[line])
    screen["type"] = "screen_content"
    out = {}
    lookahead = dict(screen)
    if provisional:
        lookahead.pop("passive_overlay_delta", None)
    _merge_passive_overlay_text(ctx, out, lookahead)
    assert "screen_text" not in out
    assert len(ctx.overlay.pending_deliveries) == 1
    result = SimpleNamespace(events=[screen, {"type": "narration", "text": "LATER", "_seq": 21}])
    _book_drained_overlay_events(ctx, result)
    rendered = format_wait_text(build_wait_data(result.events))
    assert rendered["text"].index(line) < rendered["text"].index("LATER")
    assert ctx.overlay.pending_deliveries == []
    replay = SimpleNamespace(events=[screen])
    assert _book_drained_overlay_events(ctx, replay) == []
    assert replay.events == []


def test_scoped_overlay_drain_claims_already_printed_callback_mirror():
    from types import SimpleNamespace
    from vnflight.handlers import HandlerContext, _book_drained_overlay_events, _merge_passive_overlay_text
    from vnflight.format import build_wait_data, format_wait_text

    client = MockClient()
    client.cursor = 200
    client._state_poll_serial = 1
    ctx = HandlerContext(client=client)
    line = "[ECHO-7>] THE CHAIN ACCEPTS AN OLDER MODE."
    previous = _unmirrored_callback_result("THE CHAIN ACCEPTS AN OLDER MODE.", seq=201)
    _book_drained_overlay_events(ctx, previous)
    assert line in format_wait_text(build_wait_data(previous.events))["text"]
    screen = _live_terminal_screen([line], seq=205, source_seq=106, delta=[line])
    screen["type"] = "screen_content"
    _merge_passive_overlay_text(ctx, {}, screen)
    assert len(ctx.overlay.pending_deliveries) == 1

    result = SimpleNamespace(events=[screen, {"type": "narration", "text": "Later.", "_seq": 206}])
    _book_drained_overlay_events(ctx, result)
    assert line not in format_wait_text(build_wait_data(result.events))["text"]
    assert ctx.overlay.pending_deliveries == []

    # The next identical occurrence is new, not permanently suppressed.
    repeated = _live_terminal_screen([line, line], seq=210, source_seq=111, delta=[line])
    repeated["type"] = "screen_content"
    result = SimpleNamespace(events=[repeated, {"type": "narration", "text": "Again.", "_seq": 211}])
    _book_drained_overlay_events(ctx, result)
    assert format_wait_text(build_wait_data(result.events))["text"].count(line) == 1


def test_scoped_overlay_drain_claims_cumulatively_recovered_held_row():
    from types import SimpleNamespace
    from vnflight.handlers import HandlerContext, _book_drained_overlay_events, _merge_passive_overlay_text

    client = MockClient()
    client.cursor = 10
    client._state_poll_serial = 1
    ctx = HandlerContext(client=client)

    def snapshot(seq, rows, row_seqs, delta):
        result = _live_terminal_screen(rows, seq=seq, source_seq=seq, delta=delta)
        result.update(type="screen_content", passive_overlay_row_seqs_by_screen={"echo_terminal_live": row_seqs})
        return result

    initial = SimpleNamespace(events=[snapshot(9, ["BASE"], [9], ["BASE"]),
                                      {"type": "narration", "text": "Before", "_seq": 10}])
    _book_drained_overlay_events(ctx, initial)
    _merge_passive_overlay_text(ctx, {}, snapshot(22, ["BASE", "MISSED", "NOW"], [9, 20, 22], ["NOW"]))
    assert any(row.get("_recovered_occurrence") == (20, "MISSED", 0)
               for row in ctx.overlay.pending_deliveries)
    result = SimpleNamespace(events=[snapshot(20, ["BASE", "MISSED"], [9, 20], ["MISSED"]),
                                     {"type": "narration", "text": "Between", "_seq": 21}])
    delivered = _book_drained_overlay_events(ctx, result)
    assert [row["text"] for row in delivered] == ["MISSED"]
    assert [row["text"] for row in ctx.overlay.pending_deliveries] == ["NOW"]
    assert result.events[0]["texts"] == ["MISSED"]


def test_held_overlay_row_does_not_reprint_a_callback_one_call_later():
    """The look-ahead mirror of a printed callback must not resurface."""
    from vnflight.format import build_wait_data, format_wait_text
    from vnflight.handlers import (
        HandlerContext,
        _book_drained_overlay_events,
        _merge_passive_overlay_text,
    )

    line = "[ECHO-7>] THE CHAIN ACCEPTS AN OLDER MODE."
    client = MockClient()
    client.cursor = 200
    client._state_poll_serial = 7
    ctx = HandlerContext(client=client)

    # The act renders the character callback. No screen_content row is
    # attributed to the transaction, so the in-batch mirror never matches.
    result = _unmirrored_callback_result(
        "THE CHAIN ACCEPTS AN OLDER MODE.", seq=201)
    assert _book_drained_overlay_events(ctx, result) == []
    act_out = format_wait_text(build_wait_data(result.events))
    assert act_out["text"].splitlines() == [line]

    # The same call's latest-screen look-ahead observes the panel row. It is
    # ahead of the cursor, so it is held rather than printed twice.
    screen = _live_terminal_screen(
        [line], seq=205, source_seq=106, delta=[line])
    _merge_passive_overlay_text(ctx, act_out, screen)
    assert "screen_text" not in act_out
    assert [record["text"] for record in ctx.overlay.pending_deliveries] == [
        line]

    # The next call releases the fence. The row is the occurrence the act
    # already printed, so it must not read as a new terminal line.
    client._state_poll_serial += 1
    wait_out = {}
    _merge_passive_overlay_text(ctx, wait_out, screen=None, sample_live=False)
    assert "screen_text" not in wait_out
    assert wait_out.get("_overlay_deliveries") in (None, [])
    assert ctx.overlay.pending_deliveries == []


def test_repeated_terminal_line_still_prints_after_its_mirror_is_claimed():
    """One printed callback claims one held row; the next occurrence prints."""
    from vnflight.format import build_wait_data, format_wait_text
    from vnflight.handlers import (
        HandlerContext,
        _book_drained_overlay_events,
        _merge_passive_overlay_text,
    )

    line = "[ECHO-7>] REPEAT THIS."
    client = MockClient()
    client.cursor = 200
    client._state_poll_serial = 7
    ctx = HandlerContext(client=client)

    result = _unmirrored_callback_result("REPEAT THIS.", seq=201)
    _book_drained_overlay_events(ctx, result)
    act_out = format_wait_text(build_wait_data(result.events))
    assert act_out["text"].splitlines() == [line]

    _merge_passive_overlay_text(ctx, act_out, screen=_live_terminal_screen(
        [line], seq=205, source_seq=106, delta=[line]))
    assert "screen_text" not in act_out

    client._state_poll_serial += 1
    mirrored_out = {}
    _merge_passive_overlay_text(
        ctx, mirrored_out, screen=None, sample_live=False)
    assert "screen_text" not in mirrored_out

    # The terminal genuinely prints the same text again. Nothing printed it
    # this time, so the held row is news and must render.
    _merge_passive_overlay_text(ctx, {}, screen=_live_terminal_screen(
        [line, line], seq=209, source_seq=110, delta=[line]))
    assert [record["text"] for record in ctx.overlay.pending_deliveries] == [
        line]

    client._state_poll_serial += 1
    repeat_out = {}
    _merge_passive_overlay_text(
        ctx, repeat_out, screen=None, sample_live=False)
    assert repeat_out["screen_text"] == line


# ---------------------------------------------------------------------------
# Modal overlay presentation
#
# A declared-modal panel (Echoes' LOG/KIT/MAP) is what the player sees INSTEAD
# of the scene.  The response must present the panel as the whole surface: its
# rows as the story, its own controls as the numbered list, and the covered hub
# menu named as hidden rather than silently dropped.  Closing the panel must
# hand the scene menu back with its numbering intact.
# ---------------------------------------------------------------------------


_MODAL_HUB_CHOICES = ["Check the generator", "Call Marcus", "Head outside"]
_MODAL_PANEL_ROWS = [
    "EVIDENCE LOG",
    "1. Cracked antenna mount",
    "2. Marcus's last transmission",
]


def _modal_hub_pending():
    return {
        "type": "choice_request",
        "id": "hub-7",
        "choices": list(_MODAL_HUB_CHOICES),
    }


def _modal_scene_game_state():
    return {
        "interactions": [
            {"source": "choice", "type": "choice", "index": i,
             "display_label": label, "disabled": False}
            for i, label in enumerate(_MODAL_HUB_CHOICES, 1)
        ],
        "screen_buttons": [],
    }


def _modal_scene_screen():
    return {
        "type": "screen_content",
        "screens": ["observatory_map", "nvl"],
        "texts": ["Select station section"],
    }


def _modal_panel_game_state():
    return {
        "screen_buttons": [
            {"label": "CLOSE", "screen": "evidence_screen",
             "actions": ["Hide"], "index": 1},
        ],
        "modal_overlay_screens": ["evidence_screen"],
    }


def _modal_panel_screen():
    return {
        "type": "screen_content",
        "overlay_active": True,
        "modal_screens": ["evidence_screen"],
        "modal_overlay_screens": ["evidence_screen"],
        "overlay_screens": ["echo_terminal_live", "evidence_screen"],
        "overlay_texts_by_screen": {
            "echo_terminal_live": ["> QUERY ARIA"],
            "evidence_screen": list(_MODAL_PANEL_ROWS),
        },
        "screen_names": {"evidence_screen": "LOG"},
        "texts": [
            "Select station section",
            "STATION STATUS",
            "> QUERY ARIA",
        ] + _MODAL_PANEL_ROWS,
        "buttons": [{"label": "CLOSE", "screen": "evidence_screen"}],
    }


class TestModalOverlayPresentation:
    """Open -> present panel -> close -> the menu comes back numbered."""

    def _scripted_hub(self):
        client = ScriptedBridgeClient(state={
            "status": "waiting_for_input",
            "pending_request": _modal_hub_pending(),
            "game_state": _modal_scene_game_state(),
        })
        client.set_screen(_modal_scene_screen())
        return client

    def _open_panel(self, client):
        client.script_state["game_state"] = _modal_panel_game_state()
        client.set_screen(_modal_panel_screen())

    def _close_panel(self, client):
        client.script_state["game_state"] = _modal_scene_game_state()
        client.set_screen(_modal_scene_screen())

    def test_open_close_sequence_keeps_the_numeric_contract(self):
        from vnflight.handlers import (
            HandlerContext, handle_state, render_tool_result_text,
        )

        client = self._scripted_hub()
        ctx = HandlerContext(client=client)

        before = handle_state(ctx, {"brief": False})
        assert "1: Check the generator" in before["pending"]
        assert "3: Head outside" in before["pending"]
        assert "overlay_note" not in before

        self._open_panel(client)
        during = handle_state(ctx, {"brief": False})
        # The default brief read carries the note too — an agent polling
        # state() must never be told the surface is just a CLOSE button.
        assert "hidden behind LOG" in handle_state(ctx, {})["overlay_note"]

        # The panel is the whole surface.
        assert during["text"] == "\n".join(_MODAL_PANEL_ROWS)
        assert "1: CLOSE" in during["buttons"]
        assert "pending" not in during
        # The covered menu is named, not silently dropped.
        assert during["overlay_note"] == (
            "Underlying menu hidden behind LOG: 3 choices "
            "(close the panel to act)"
        )
        rendered = render_tool_result_text(during)
        assert "hidden behind LOG" in rendered
        assert "Check the generator" not in rendered
        # The note sits with the surface it describes, above the controls.
        assert rendered.index("hidden behind LOG") < rendered.index("CLOSE")

        self._close_panel(client)
        after = handle_state(ctx, {"brief": False})

        assert "overlay_note" not in after
        assert "1: Check the generator" in after["pending"]
        assert "3: Head outside" in after["pending"]
        assert after["_data"]["pending"]["choices"][0]["index"] == 1
        # Re-presented fresh: the menu is not treated as already delivered.
        assert "Check the generator" in render_tool_result_text(after)

    def test_label_act_on_a_covered_choice_is_refused(self):
        from vnflight.handlers import HandlerContext, handle_act

        client = self._scripted_hub()
        ctx = HandlerContext(client=client)
        self._open_panel(client)

        result = handle_act(ctx, {"target": "Call Marcus", "wait": False})

        assert result["_modal_overlay_hides_target"] is True
        assert "hidden behind LOG" in result["error"]
        # Exact unified wording (the two refusal arms and the overlay_note
        # used to disagree on phrasing).
        assert result["error"] == (
            "Did not act — 'Call Marcus' is hidden behind LOG. Close the "
            "panel (act on CLOSE) or use the panel's own buttons."
        )
        # Fail closed: nothing was clicked through the panel.
        assert not [path for path, _ in client.http_posts if "act" in path]

    def test_hidden_choice_refusal_wins_over_ambiguity_check(self):
        """Precedence (composes with f4f64a16's exact-button-wins fix): a
        label act naming a covered choice is refused by the modal-panel
        check BEFORE ``_resolve_label_interaction`` (the ambiguity resolver)
        ever runs. The modal refusal always wins over the ambiguity refusal
        for a covered target — it fires first and unconditionally, so the
        two can never compete for the same act call.
        """
        from unittest.mock import patch
        from vnflight.handlers import HandlerContext, handle_act

        client = self._scripted_hub()
        ctx = HandlerContext(client=client)
        self._open_panel(client)

        with patch(
            "vnflight.act_resolution._resolve_label_interaction"
        ) as mock_resolve:
            result = handle_act(ctx, {"target": "Call Marcus", "wait": False})

        # The ambiguity resolver never even ran.
        mock_resolve.assert_not_called()
        assert result["_modal_overlay_hides_target"] is True
        assert "_ambiguous_act_target" not in result
        assert "hidden behind LOG" in result["error"]

    def test_panel_controls_stay_actable_while_the_panel_is_open(self):
        from vnflight.handlers import (
            _modal_overlay_hidden_label_refusal, HandlerContext, handle_state,
        )

        client = self._scripted_hub()
        ctx = HandlerContext(client=client)
        self._open_panel(client)
        rendered = handle_state(ctx, {"brief": False})

        assert _modal_overlay_hidden_label_refusal("CLOSE", rendered) is None

    def test_undeclared_overlay_does_not_refuse_label_acts(self):
        """an adapter game's blocking journal keeps its existing behavior."""
        from vnflight.handlers import (
            _modal_overlay_hidden_label_refusal, HandlerContext, handle_state,
        )

        client = self._scripted_hub()
        ctx = HandlerContext(client=client)
        screen = _modal_panel_screen()
        screen.pop("modal_overlay_screens")
        client.script_state["game_state"] = {
            "screen_buttons": [
                {"label": "CLOSE", "screen": "journal", "index": 1},
            ],
        }
        client.set_screen(screen)
        rendered = handle_state(ctx, {"brief": False})

        assert "overlay_note" not in rendered
        assert "_hidden_menu" not in rendered["_data"]
        assert _modal_overlay_hidden_label_refusal(
            "Call Marcus", rendered) is None


# ---------------------------------------------------------------------------
# The act that OPENS a modal panel once dropped every one of
# the panel's text rows.  9/9 act('LOG') returned "1: CLOSE" and nothing else;
# 6/6 act('KIT') lost the x0 quantity rows and an agent had to guess its
# inventory; a state() on the very same open panel rendered the whole body.
#
# Mechanism, from the bridge log (playthrough_20260903_080625.jsonl, s02):
#
#   08:13:17.238 _seq=1216 command_result act LOG            (accepted)
#   08:13:17.258 _seq=1218 screen_content texts=['Evidence'] MID-CLICK frame
#   08:13:17.668 _seq=1223 screen_content overlay_active=true, the panel
#   08:13:17.668 _seq=1224 screen_text   13 station-log rows, action_id=8
#   08:13:17.668 _seq=1225 game_state    interactions=[evidence_screen:CLOSE]
#   08:13:18.922            act('LOG') RETURNS -- "1: CLOSE", no rows
#
# The bridge stamps ``settled_screen`` on the transaction when it first
# observes the action's boundary, which for a panel toggle is the MID-CLICK
# frame.  handle_wait prefers that stamped snapshot over a live /screen read,
# so build_state_data never entered its overlay branch: no _screen_texts and
# no _modal_overlay_screens, while the buttons still came from the live
# game_state.  The drained screen_text rows were then deleted outright by
# _clear_stale_screen_text_for_current_decision, which read "buttons, and no
# overlay in the state data" as a fresh underlay decision.
# ---------------------------------------------------------------------------


_KIT_PANEL_ROWS = [
    "FIELD KIT",
    "AETHON // PERSONNEL ISSUE",
    "POWER CELL x0",
    "DATA DRIVE x0",
    "COUPLING x0",
]

_LOG_PANEL_ROWS = [
    "STATION LOG",
    "EVIDENCE // PROCESS RECORD",
    "EVIDENCE ENTRIES",
    "Anomalous signal decoded - addressed to Elara by name",
]


def _panel_hub_game_state():
    """The Echoes location hub: navigation row plus the KIT/LOG toggles."""
    return {
        "interactions": [
            {"id": "observatory_map:HABITAT", "display_label": "HABITAT",
             "type": "choice", "disabled": False, "source": "button",
             "screen": "observatory_map", "index": 1,
             "category": "navigation"},
            {"id": "observatory_hud:KIT", "display_label": "KIT",
             "type": "other", "disabled": False, "source": "button",
             "screen": "observatory_hud", "index": 1,
             "wait_after_action": True},
            {"id": "observatory_hud:LOG", "display_label": "LOG",
             "type": "other", "disabled": False, "source": "button",
             "screen": "observatory_hud", "index": 2,
             "wait_after_action": True},
        ],
        "screen_buttons": [
            {"label": "HABITAT", "screen": "observatory_map", "index": 1,
             "category": "navigation"},
            {"label": "KIT", "screen": "observatory_hud", "index": 1},
            {"label": "LOG", "screen": "observatory_hud", "index": 2},
        ],
    }


def _panel_hub_screen():
    return {
        "type": "screen_content",
        "_seq": 100, "_source_id": "game-a", "_source_seq": 100,
        "screens": ["observatory_map", "observatory_hud"],
        "texts": ["AETHON OBSERVATORY", "Select station section"],
        "buttons": [
            {"label": "HABITAT", "screen": "observatory_map"},
            {"label": "KIT", "screen": "observatory_hud"},
            {"label": "LOG", "screen": "observatory_hud"},
        ],
    }


def _panel_click_frame_screen():
    """The frame the bridge stamps as the transaction's ``settled_screen``."""
    return {
        "type": "screen_content",
        "_seq": 110, "_source_id": "game-a", "_source_seq": 110,
        "screens": ["observatory_map", "observatory_hud"],
        "texts": ["Evidence"],
        "buttons": [{"label": "HABITAT", "screen": "observatory_map"}],
    }


def _open_panel_game_state(tag):
    return {
        "interactions": [
            {"id": "{}:CLOSE".format(tag), "display_label": "CLOSE",
             "type": "other", "disabled": False, "source": "button",
             "screen": tag, "index": 1, "wait_after_action": True},
        ],
        "screen_buttons": [
            {"label": "CLOSE", "screen": tag, "actions": ["Hide"], "index": 1},
        ],
        "modal_overlay_screens": [tag],
    }


def _open_panel_screen(tag, name, rows):
    return {
        "type": "screen_content",
        "_seq": 120, "_source_id": "game-a", "_source_seq": 120,
        "action_id": 8,
        "overlay_active": True,
        "modal_screens": [tag],
        "modal_overlay_screens": [tag],
        "overlay_screens": [tag],
        "overlay_generations": {tag: "instance:4"},
        "overlay_texts": list(rows),
        "overlay_texts_by_screen": {tag: list(rows)},
        "screen_names": {tag: name},
        "screens": ["observatory_map", "observatory_hud", tag],
        "texts": ["AETHON OBSERVATORY", "Select station section"] + list(rows),
        "buttons": [{"label": "CLOSE", "screen": tag}],
        "interactions": list(_open_panel_game_state(tag)["interactions"]),
    }


def _open_panel_text_event(tag, rows):
    """The durable screen_text the panel's frame emits, attributed to the act
    that opened it (``action_id`` 8 in the live trace)."""
    return {
        "type": "screen_text",
        "texts": list(rows),
        "screens": [tag],
        "_seq": 121, "_source_id": "game-a", "_source_seq": 121,
        "action_id": 8,
    }


def _panel_opening_bridge(tag, name, rows, *, panel_delay=0.0,
                          screen_lag=False, text_event=True):
    """A scripted bridge whose act(label) opens a declared modal panel.

    Sequence fidelity, all three parts taken from the live trace:

    * the accepted transaction carries ``settled_screen`` = the MID-CLICK
      frame, exactly as the bridge stamps it at the first observed boundary;
    * the panel's screen_content + screen_text land ``panel_delay`` seconds
      later, attributed to the act, and reach the handler through the
      action-scoped ``/transaction`` drain a real act uses;
    * ``/screen`` and ``/game_state`` flip to the panel at the same instant,
      because both come from the same shim frame.

    ``screen_lag`` holds ``/screen`` on the click frame forever while the
    game_state and the attributed events still carry the panel — the shape
    the ``modal_panel_open`` guard exists for.
    """
    client = ScriptedBridgeClient(state={
        "status": "running",
        "game_state": _panel_hub_game_state(),
    })
    client.set_screen(_panel_hub_screen())
    state = {"panel_at": None}
    panel_screen = _open_panel_screen(tag, name, rows)
    panel_text = _open_panel_text_event(tag, rows)

    def flip():
        if state["panel_at"] is None or time.monotonic() < state["panel_at"]:
            return
        state["panel_at"] = None
        if not screen_lag:
            client.set_screen(dict(panel_screen))
        client.script_state["game_state"] = _open_panel_game_state(tag)
        transaction = client.script_state.get("transaction")
        if isinstance(transaction, dict):
            transaction["events"] = (
                [dict(panel_screen), dict(panel_text)] if text_event
                else [dict(panel_screen)]
            )

    scripted_get = client._get
    scripted_post = client._post

    def _get(path, params=None, timeout=5.0):
        flip()
        if path == "/transaction" and (params or {}).get("ack"):
            transaction = client.script_state.get("transaction")
            if isinstance(transaction, dict):
                transaction["events"] = []
        return scripted_get(path, params=params, timeout=timeout)

    def _post(path, data, timeout=5.0):
        scripted_post(path, data, timeout=timeout)
        if path == "/command" and (data or {}).get("name") == "act":
            state["panel_at"] = time.monotonic() + panel_delay
            client.script_state["transaction"] = {
                "action_nonce": (data or {}).get("nonce"), "action_id": 8,
                "transaction_state": "settled", "pending": False,
                "resolved_as": "button", "interaction_type": "other",
                "wait_after_action": True,
                "label": ((data or {}).get("args") or {}).get("label"),
                "screen": "observatory_hud",
                "settled_screen": _panel_click_frame_screen(),
                "delivery_end": 121,
                "events": [],
                "ok": True, "success": True,
            }
            flip()
            return 200, dict(client.script_state["transaction"])
        return 200, {"ok": True}

    client._get = _get
    client._post = _post
    return client


class TestModalPanelOpeningAct:
    """The act that opens a panel must render the panel, not just its CLOSE."""

    @pytest.fixture(autouse=True)
    def _virtual_panel_clock(self, monkeypatch, simulated_host_time):
        monkeypatch.setitem(globals(), "time", simulated_host_time)

    def test_open_act_renders_the_log_panel_body(self):
        from vnflight.handlers import (
            HandlerContext, handle_act, render_tool_result_text,
        )

        client = _panel_opening_bridge(
            "evidence_screen", "LOG", _LOG_PANEL_ROWS)
        ctx = HandlerContext(client=client)

        result = handle_act(ctx, {"target": "LOG", "timeout": 20})
        rendered = render_tool_result_text(result)

        # This response used to be "--- OTHER ---\n  1: CLOSE" entire.
        for row in _LOG_PANEL_ROWS:
            assert row in rendered, row
        assert "1: CLOSE" in rendered
        # Panel-primary: the body reads before the controls.
        assert rendered.index("STATION LOG") < rendered.index("CLOSE")
        # Nothing is hidden behind this panel — the hub is a button row, not
        # a numbered menu — so the note must stay silent.
        assert "overlay_note" not in result
        assert "hidden behind" not in rendered

    def test_open_act_keeps_the_kit_quantity_rows(self):
        """The buttons named the items, so the loss of x0 was silent."""
        from vnflight.handlers import (
            HandlerContext, handle_act, render_tool_result_text,
        )

        client = _panel_opening_bridge(
            "equipment_screen", "KIT", _KIT_PANEL_ROWS)
        ctx = HandlerContext(client=client)

        rendered = render_tool_result_text(
            handle_act(ctx, {"target": "KIT", "timeout": 20}))

        assert "POWER CELL x0" in rendered
        assert "DATA DRIVE x0" in rendered
        assert "COUPLING x0" in rendered

    def test_open_act_polls_briefly_for_a_late_panel(self):
        """Rows that land a second after the surface change still make it."""
        from vnflight.handlers import (
            HandlerContext, handle_act, render_tool_result_text,
        )

        client = _panel_opening_bridge(
            "equipment_screen", "KIT", _KIT_PANEL_ROWS, panel_delay=1.0)
        ctx = HandlerContext(client=client)

        started = time.monotonic()
        rendered = render_tool_result_text(
            handle_act(ctx, {"target": "KIT", "timeout": 20}))
        elapsed = time.monotonic() - started

        assert "POWER CELL x0" in rendered
        # Bounded: the old behaviour for this class of act was a 60 s hold.
        assert elapsed < 15.0

    def test_rows_that_miss_the_act_arrive_once_on_the_next_wait(self):
        """The panel never reaches /screen in time: nothing may be lost."""
        from vnflight.handlers import (
            HandlerContext, handle_act, handle_wait, render_tool_result_text,
        )

        client = _panel_opening_bridge(
            "equipment_screen", "KIT", _KIT_PANEL_ROWS, panel_delay=60.0)
        ctx = HandlerContext(client=client)

        act_rendered = render_tool_result_text(
            handle_act(ctx, {"target": "KIT", "timeout": 6}))
        assert "POWER CELL x0" not in act_rendered

        # The panel lands after the act gave up.
        client.set_screen(_open_panel_screen(
            "equipment_screen", "KIT", _KIT_PANEL_ROWS))
        client.script_state["game_state"] = _open_panel_game_state(
            "equipment_screen")

        first = render_tool_result_text(handle_wait(ctx, {"timeout": 2}))
        assert first.count("POWER CELL x0") == 1
        assert "1: CLOSE" in first

    def test_open_act_matches_what_state_renders_on_the_same_panel(self):
        """No attributed screen_text at all: the panel body must still come
        from the panel's own frame, exactly as state() reads it."""
        from vnflight.handlers import (
            HandlerContext, handle_act, handle_state, render_tool_result_text,
        )

        client = _panel_opening_bridge(
            "equipment_screen", "KIT", _KIT_PANEL_ROWS, text_event=False)
        ctx = HandlerContext(client=client)

        act_rendered = render_tool_result_text(
            handle_act(ctx, {"target": "KIT", "timeout": 20}))
        state_rendered = render_tool_result_text(
            handle_state(ctx, {"brief": False}))

        for row in _KIT_PANEL_ROWS:
            assert row in act_rendered, row
            assert row in state_rendered, row

    def test_drained_panel_rows_survive_a_lagging_screen_cache(self):
        """/screen never catches up; the attributed screen_text still shows.

        This is the half of the loss that could never be recovered: the rows
        arrive as a durable, cursor-advancing ``screen_text`` event, and
        _clear_stale_screen_text_for_current_decision used to delete them
        because the composed decision data carried buttons and no overlay.
        """
        from vnflight.handlers import (
            HandlerContext, handle_act, render_tool_result_text,
        )

        client = _panel_opening_bridge(
            "equipment_screen", "KIT", _KIT_PANEL_ROWS, screen_lag=True)
        ctx = HandlerContext(client=client)

        rendered = render_tool_result_text(
            handle_act(ctx, {"target": "KIT", "timeout": 10}))

        assert "POWER CELL x0" in rendered
        assert rendered.count("POWER CELL x0") == 1

    def test_open_act_does_not_repoll_the_panel_as_a_stale_shell(self):
        """A panel is the settled surface, so the act must not spend six more
        seconds polling for a successor that will never come."""
        from vnflight.handlers import (
            HandlerContext, handle_act, render_tool_result_text,
        )

        client = _panel_opening_bridge(
            "evidence_screen", "LOG", _LOG_PANEL_ROWS)
        ctx = HandlerContext(client=client)

        started = time.monotonic()
        rendered = render_tool_result_text(
            handle_act(ctx, {"target": "LOG", "timeout": 20}))

        assert "STATION LOG" in rendered
        assert time.monotonic() - started < 5.0

    def test_panel_naming_refusal_never_creates_a_refusal_of_its_own(self):
        """The button arm renames an act that is already being refused; it
        must stay inert on the ordinary pre-act check, where nothing has yet
        proved the target unreachable."""
        from vnflight.handlers import (
            HandlerContext, handle_act, handle_state,
            _modal_overlay_hidden_label_refusal,
        )

        client = _panel_opening_bridge(
            "equipment_screen", "KIT", _KIT_PANEL_ROWS)
        ctx = HandlerContext(client=client)
        handle_act(ctx, {"target": "KIT", "timeout": 20})
        rendered = handle_state(ctx, {"brief": False})

        assert rendered["_data"]["_modal_overlay_panel"] == "KIT"
        # Default (pre-act) call: silent, exactly as before.
        assert _modal_overlay_hidden_label_refusal("LOG", rendered) is None
        # A visible panel control is never renamed away either.
        assert _modal_overlay_hidden_label_refusal(
            "CLOSE", rendered, unresolved=True) is None
        named = _modal_overlay_hidden_label_refusal(
            "LOG", rendered, unresolved=True)
        assert "KIT" in named["error"]
        assert named["_target_not_visible_at_act"] is True
        assert "hidden behind" not in named["error"]

    def test_refused_button_act_names_the_open_panel(self):
        """KIT and LOG fired in one batch — the second act was
        told LOG 'is not in the rendered choices or controls' while LOG was
        one CLOSE away."""
        from vnflight.handlers import HandlerContext, handle_act

        client = _panel_opening_bridge(
            "equipment_screen", "KIT", _KIT_PANEL_ROWS)
        ctx = HandlerContext(client=client)
        handle_act(ctx, {"target": "KIT", "timeout": 20})

        result = handle_act(ctx, {"target": "LOG", "wait": False})

        assert result.get("_target_not_visible_at_act") is True
        assert "hidden behind" not in result["error"]
        assert "KIT" in result["error"]
        assert "close the panel" in result["error"].lower()
        assert "not in the rendered choices or controls" not in result["error"]
        # Fail closed: nothing was clicked through the panel.
        assert [
            body for path, body in client.http_posts
            if body.get("name") == "act"
            and (body.get("args") or {}).get("label") == "LOG"
        ] == []


class TestAnomalyVisibility:
    """A crashed game must reach the agent, not just the operator.

    In recorded runs, every agent sat on a Ren'Py exception screen: the
    bridge reported the exception, operator tooling showed it, and
    the agents' own wait()/state()/act() output showed only the exception
    screen's buttons — so they clicked Ignore/Rollback for dozens of turns.
    """

    def test_note_leads_the_rendered_output(self):
        from vnflight.handlers import render_tool_result_text

        rendered = render_tool_result_text({
            "anomaly_note": "GAME ERROR (renpy_exception): boom",
            "text": "some story",
            "buttons": "1: Rollback",
        })

        assert rendered.startswith("⚠ GAME ERROR (renpy_exception): boom")
        # It is a section of its own, above the surfaces that look normal
        # on an exception screen.
        assert rendered.index("boom") < rendered.index("some story")
        assert rendered.index("boom") < rendered.index("Rollback")

    def test_error_and_warning_still_outrank_it(self):
        from vnflight.handlers import render_tool_result_text

        rendered = render_tool_result_text({
            "error": "act failed",
            "warning": "recovery attempted",
            "anomaly_note": "GAME ERROR (renpy_exception): boom",
        })

        assert rendered.index("act failed") < rendered.index("recovery")
        assert rendered.index("recovery") < rendered.index("boom")

    def test_absent_note_changes_nothing(self):
        from vnflight.handlers import render_tool_result_text

        assert render_tool_result_text({"text": "story"}) == "story"

    def test_wait_renders_a_bridge_exception_for_the_agent(self, ctx):
        from vnflight.handlers import handle_wait, render_tool_result_text

        exception_event = {
            "type": "anomaly",
            "kind": "renpy_exception",
            "details": {
                "type": "renpy_exception",
                "message": "Ren'Py exception: While running game code",
            },
        }
        ctx.client._wait_result = MockWaitResult(events=[exception_event])

        rendered = render_tool_result_text(
            handle_wait(ctx, {"timeout": 0, "_result_deadline": 0}))

        assert "GAME ERROR" in rendered
        assert "renpy_exception" in rendered

    def test_act_promotes_the_note_from_its_settle_wait(self):
        """act() renders through _merge_newer_render; a note the nested
        wait produced must survive the promotion."""
        from vnflight.handlers import _merge_newer_render

        result = {"ok": True}
        _merge_newer_render(result, {
            "text": "story",
            "anomaly_note": "GAME ERROR (renpy_exception): boom",
        }, keep_story=False)

        assert result["anomaly_note"] == "GAME ERROR (renpy_exception): boom"

    def test_wait_carries_the_current_bridge_latch(self):
        """A wait that starts after the crash was first streamed still
        shows an unresolved latch: the merged decision snapshot carries
        it, so the exception screen is reported for as long as it is up."""
        from vnflight.handlers import _merge_decision_data

        data = {"status": {}}
        latch = {"type": "anomaly", "kind": "renpy_exception",
                 "details": {"message": "boom"}, "_latched_at": 1.0}
        _merge_decision_data(data, {"anomalies": [latch]})

        assert data["anomalies"] == [latch]

    def test_context_setting_suppresses_it(self, ctx):
        from vnflight.handlers import handle_wait, render_tool_result_text

        ctx.anomaly_visibility = "off"
        ctx.client._wait_result = MockWaitResult(events=[{
            "type": "anomaly",
            "kind": "renpy_exception",
            "details": {"type": "renpy_exception", "message": "boom"},
        }])

        rendered = render_tool_result_text(
            handle_wait(ctx, {"timeout": 0, "_result_deadline": 0}))

        assert "GAME ERROR" not in rendered


# ---------------------------------------------------------------------------
# From-zero install findings (2026-09-14): dead bridge, CLI output codec
# ---------------------------------------------------------------------------

def test_handle_state_marks_a_read_nobody_answered(ctx):
    from vnflight.handlers import handle_state

    ctx.client._state = {}
    assert handle_state(ctx, {})["_data"].get("_state_unavailable") is True

    ctx.client._state = {"status": "running"}
    assert "_state_unavailable" not in handle_state(ctx, {})["_data"]


def test_act_with_no_answering_bridge_says_so_instead_of_blaming_narration(ctx):
    """`act 1` with nothing launched used to answer "nothing is numbered
    right now (narration in progress)": the empty state read looked like
    a story screen with zero numbered items."""
    from vnflight.handlers import handle_act

    ctx.client._state = {}

    result = handle_act(ctx, {"target": "1", "wait": False})

    # An outage has its own refusal; an empty read is not a
    # reason to launch (following that on a private bridge stops the game).
    assert "could not be read" in result["error"]
    assert "launch" not in result["error"].lower()
    assert result["reason"] == "state_unavailable"
    assert "narration" not in result["error"]
    assert not any(name == "act" for name, _ in ctx.client.calls)


def test_run_cli_decodes_the_child_as_utf8(ctx, monkeypatch, mock_credential_session):
    """MCP stop output arrived as mojibake: the child printed UTF-8
    (PYTHONIOENCODING) and _run_cli decoded it with the console codec."""
    from types import SimpleNamespace
    import subprocess
    from vnflight import handlers

    seen = {}

    def fake_run(cmd, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(returncode=0, stdout="✓ Stopped game (PID 1) — done\n", stderr="")

    from vnflight import lifecycle_handlers as _lifecycle_handlers
    monkeypatch.setattr(_lifecycle_handlers, "_cli_invocation", lambda: (["python", "vnflight.py"], None))
    monkeypatch.setattr(subprocess, "run", fake_run)

    result = handlers._run_cli(ctx, "--yes", "stop")

    assert result == {"ok": True, "output": "✓ Stopped game (PID 1) — done"}
    assert seen["encoding"] == "utf-8"
    assert seen["errors"] == "replace"
    assert seen["env"]["PYTHONIOENCODING"] == "utf-8"


def test_render_tool_result_text_keeps_the_alarm_glyph_for_game_errors_only():
    from vnflight.handlers import render_tool_result_text

    rendered = render_tool_result_text(
        {"warning": "No choice yet; call wait() to continue."})
    assert rendered.startswith("Note: No choice yet")
    assert "⚠" not in rendered

    rendered = render_tool_result_text({"anomaly_note": "GAME ERROR (renpy_exception): boom"})
    assert rendered.startswith("⚠ GAME ERROR")

@pytest.mark.parametrize("modal", [True, False])
def test_act_returned_console_replaces_consumed_menu_binding(ctx, modal):
    from vnflight.client import actionable_state_snapshot
    from vnflight.handlers import _bind_returned_pending, handle_act, handle_state

    interactions = [{
        "id": "1", "type": "choice", "source": "button", "index": 1,
        "display_label": "Audit records", "screen": "console",
        "action_names": ["Return"], "action_strs": ["Return value=audit"],
        "category": "choices", "story_entry": True,
    }]
    buttons = [{
        "label": "Audit records", "index": 1, "screen": "console",
        "actions": ["Return"], "action_strs": ["Return value=audit"],
        "category": "choices",
    }]
    screen = {"screens": ["console"], "buttons": buttons,
              "interactions": interactions, "choices": ["Audit records"]}
    if modal:
        screen["modal_screens"] = ["console"]
    state = {"status": "running", "screen": screen,
             "game_state": dict(screen, screen_buttons=buttons)}
    ctx.client._state = state
    ctx.client._screen = screen
    # Act composition deliberately suppresses state()/wait() cache updates:
    # only the final returned boundary authorizes the next number.
    from vnflight.handlers import _COMPOSING_ACT_RESPONSE
    composition_token = _COMPOSING_ACT_RESPONSE.set(1)
    rendered = handle_state(ctx, {"brief": False})
    ctx.client.last_request_id = "lab-menu"
    ctx.client.last_choices = ["Enter console", "Leave"]
    ctx.client.last_actionable_snapshot = actionable_state_snapshot({
        "pending_request": {"id": "lab-menu", "type": "choice_request",
                            "choices": ["Enter console", "Leave"]}})
    ctx.client._acted_request_id = "lab-menu"

    _bind_returned_pending(ctx, rendered, acted_request_id="lab-menu")
    assert ctx.client.last_request_id is None
    assert ctx.client.last_actionable_snapshot == actionable_state_snapshot(state)
    _COMPOSING_ACT_RESPONSE.reset(composition_token)
    result = handle_act(ctx, {"target": "1", "wait": False})
    assert not result.get("_stale_numeric_act"), result
    assert any(name == "act_transaction" for name, _ in ctx.client.calls)


def test_console_render_binding_does_not_authorize_changed_return_target(ctx):
    from vnflight.client import actionable_state_snapshot
    from vnflight.handlers import _bind_returned_pending, handle_act, handle_state

    screen = {"screens": ["console"], "modal_screens": ["console"],
              "buttons": [{"label": "Use", "index": 1, "screen": "console",
                           "actions": ["Return"], "action_strs": ["Return value=first"]}],
              "interactions": [{"id": "1", "display_label": "Use", "index": 1,
                                "screen": "console", "source": "button", "type": "button",
                                "action_strs": ["Return value=first"]}]}
    state = {"status": "running", "screen": screen,
             "game_state": dict(screen, screen_buttons=screen["buttons"])}
    ctx.client._state = state
    ctx.client._screen = screen
    from vnflight.handlers import _COMPOSING_ACT_RESPONSE
    composition_token = _COMPOSING_ACT_RESPONSE.set(1)
    rendered = handle_state(ctx, {"brief": False})
    _bind_returned_pending(ctx, rendered)
    previous = actionable_state_snapshot(state)
    assert ctx.client.last_actionable_snapshot == previous
    screen["interactions"][0]["action_strs"] = ["Return value=second"]
    _COMPOSING_ACT_RESPONSE.reset(composition_token)
    result = handle_act(ctx, {"target": "1", "wait": False})
    assert result.get("reason") == "stale_numbered_surface"
    assert not any(name == "act_transaction" for name, _ in ctx.client.calls)

@pytest.mark.parametrize("has_story", [False, True])
def test_failed_act_drains_receipt_in_its_original_response(ctx, monkeypatch, simulated_host_time, has_story):
    from vnflight import handlers
    monkeypatch.setitem(globals(), "time", simulated_host_time)
    ctx.client._state = _menu_state('Start')

    failure = {"action_nonce": "cancelled", "transaction_state": "failed",
               "error": "Cancelled before dispatch", "ok": False}
    ctx.client._act_transaction_result = dict(failure)
    ctx.client._active_action_nonces = ["cancelled"]
    drains = []

    def scoped_wait(context, params):
        drains.append(params)
        context.client._active_action_nonces.remove("cancelled")
        return dict(transaction=failure, **({"text": "An owned consequence."}
                                           if has_story else {}))

    monkeypatch.setattr(_act_handlers, "handle_wait", scoped_wait)
    result = handlers.handle_act(ctx, {"target": "Start"})
    assert result["transaction_state"] == "failed"
    assert "Cancelled before dispatch" in result["error"]
    assert len(drains) == 1 and drains[0]["action_nonce"] == "cancelled"
    assert "cancelled" not in ctx.client._active_action_nonces
    if has_story:
        assert "An owned consequence." in result["text"]
    # The next call no longer has an unread cancelled transaction to reject.
    ctx.client._next_auto_action_nonce = lambda: next(iter(ctx.client._active_action_nonces), None)
    assert handlers._drain_previous_action_before_act(
        ctx, handlers._ActCall(params={}, target="Start", act_deadline=time.monotonic() + 5)) is None


@pytest.mark.parametrize("fmt", ["debug", "html"])
def test_handle_tool_never_composes_for_a_format_no_reply_renders(fmt):
    from vnflight.handlers import HandlerContext, handle_tool
    client = MockClient()
    client._wait_result = MockWaitResult(events=[{"type": "narration", "text": "A line.", "_seq": 1}])
    result = handle_tool(HandlerContext(client=client), "wait", {"timeout": 0, "format": fmt})
    if fmt == "debug":
        # Composed as json, its full envelope: the line is delivered in it.
        assert "A line." in str(result.get("story"))
    else:
        assert result["reason"] == "invalid_argument" and not client.calls


def test_closed_stream_followed_by_an_outage_never_offers_cached_choices(ctx):
    from vnflight import handlers
    ctx.client._bridge_up = False
    ctx.client._stream_closed_seen = True
    ctx.client._stream_process = "gone"
    result = dict(transaction_state="applied", buttons="2: Stale", controls=[{"number": 2}],
                  _data={"buttons": [{"label": "Stale"}]})
    assert handlers._stop_bridge_unreachable_act(ctx, result)
    handlers._finish_stream_reply(ctx, result)
    text = handlers.render_tool_result_text(result)
    assert "Stale" not in text and not result.get("controls") and "wait(" not in text, text
    assert text.count("session is over") == 1, text
    later = dict(reason="bridge_unavailable", error="Please retry")
    handlers._finish_stream_reply(ctx, later)
    text = handlers.render_tool_result_text(later)
    assert "retry" not in text and text.count("session is over") == 1, text


def test_pending_closure_keeps_only_the_final_drain_instruction(ctx):
    from vnflight import handlers
    from vnflight.act_settle import act_story_handback_hint
    result = dict(warning=act_story_handback_hint(), _ended_by="story_window",
                  closure_note=handlers._closure_note(ctx))
    handlers._finish_stream_reply(ctx, result)
    text = handlers.render_tool_result_text(result)
    assert "No choice yet" not in text and text.count("wait") == 1, text
