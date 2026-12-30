"""Overlay transition, story-pause verdict, handback binding, pacing, and transcript handler tests."""

from vnflight import act_settle_handlers as _act_settle_handlers
from format_helpers import patch_text_interface
import time
import pytest
from host_spec_helpers import MockClient, MockWaitResult, ScriptedBridgeClient
from handler_suite_helpers import (
    client,
    ctx,
)


# ---------------------------------------------------------------------------
# Overlay/screen transitions burned the whole act budget
# ---------------------------------------------------------------------------
#
# Echoes of Tomorrow, from a recorded bridge log:
#
#   21:31:10.806  act('LOG')
#   21:31:11.126  command_result  act ok  resolved_as=button
#                                 interaction_type=other wait_after_action=True
#   21:31:11.600  screen_text / game_state -> evidence_screen, button CLOSE
#   21:31:11.727  ... and then NOTHING but screenshots
#   21:32:10.829  act returns, 60.02 s, with the correct STATION LOG panel
#
# The mod marks KIT/LOG/CLOSE with `_wait_after_action` so the post-click
# rebuild is observed; `_button_action_is_story_entry` reads that same flag as
# "this is a Start-like story entry", and the story-entry drain in
# `_settle_wait_after_action` has no stopping condition except story or a new
# choice request.  A panel toggle produces neither, so it waited out the whole
# budget.  In one set of recorded runs, 15 of 130 sixty-second acts had 59 s
# of pure bridge silence before returning; the rest were genuinely long
# scenes still emitting
# narration at the deadline.

def _overlay_toggle_overlay_act_result(**overrides):
    result = {
        "ok": True,
        "success": True,
        "resolved_as": "button",
        "interaction_type": "other",
        "wait_after_action": True,
        "label": "LOG",
        "screen": "observatory_hud",
    }
    result.update(overrides)
    return result


_OVERLAY_TOGGLE_HUB_BUTTONS = "--- OTHER ---\n  1: KIT\n  2: LOG"
_OVERLAY_TOGGLE_PANEL_BUTTONS = "--- OTHER ---\n  1: CLOSE"
# A pre-act rendered state as handle_state returns it: formatted text plus
# the structured controls the action-surface signature compares.
_OVERLAY_TOGGLE_HUB = {
    "buttons": _OVERLAY_TOGGLE_HUB_BUTTONS,
    "_data": {"buttons": [{"label": "KIT", "screen": "observatory_hud"},
                          {"label": "LOG", "screen": "observatory_hud"}]},
}


class _OverlayToggleWaitClient(MockClient):
    """One scoped settle wait, then a bridge that never says anything again."""

    def __init__(self, first_wait, act_result=None):
        super().__init__()
        self._act_result = act_result or _overlay_toggle_overlay_act_result()
        self._first_wait = first_wait
        self.wait_calls = 0

    def wait(self, timeout=60, **kw):
        self.calls.append(("wait", {"timeout": timeout, **kw}))
        self.wait_calls += 1
        if self.wait_calls == 1:
            return self._first_wait
        # Post-transition silence: advance virtual clock as a quiet wait would.
        from vnflight import handlers
        handlers.time.sleep(min(0.25, max(0.01, float(timeout))))
        return MockWaitResult()


def _overlay_toggle_panel_wait(transaction_state="settled"):
    return MockWaitResult(
        screen={
            "type": "screen_content",
            "screens": ["evidence_screen"],
            "buttons": [{"label": "CLOSE", "screen": "evidence_screen"}],
        },
        transaction={
            "action_nonce": "n1",
            "action_id": 7,
            "transaction_state": transaction_state,
            "pending": transaction_state != "settled",
        },
    )


def _overlay_toggle_settle(client, *, pre_rendered, timeout=4.0):
    from vnflight import handlers
    from vnflight.handlers import HandlerContext

    result = dict(client._act_result)
    result["action_nonce"] = "n1"
    ctx = HandlerContext(client=client)
    started = handlers.time.monotonic()
    handlers._settle_wait_after_action(
        ctx,
        result,
        {"timeout": timeout, "action_nonce": "n1"},
        button_context=True,
        pre_state_sig=None,
        pre_rendered=pre_rendered,
        pre_visible_sig=handlers._visible_output_signature(pre_rendered),
        pre_pending_id=None,
        pre_was_button_only=True,
    )
    return result, handlers.time.monotonic() - started


def test_overlay_act_returns_on_the_new_rendered_surface(simulated_host_time):
    """act('LOG') must return the panel, not wait out the act budget."""
    client = _OverlayToggleWaitClient(_overlay_toggle_panel_wait())
    pre = dict(_OVERLAY_TOGGLE_HUB)

    result, elapsed = _overlay_toggle_settle(client, pre_rendered=pre)

    assert "CLOSE" in result["buttons"]
    # The story-entry drain never ran: one scoped settle wait and nothing more.
    assert client.wait_calls == 1
    assert elapsed < 2.0


def test_overlay_drain_still_runs_without_a_settled_receipt(simulated_host_time):
    """No settle evidence means the successor may still be rendering."""
    client = _OverlayToggleWaitClient(_overlay_toggle_panel_wait(transaction_state="applied"))
    pre = dict(_OVERLAY_TOGGLE_HUB)

    _result, elapsed = _overlay_toggle_settle(client, pre_rendered=pre, timeout=1.0)

    assert client.wait_calls > 1
    assert elapsed >= 1.0


def test_overlay_drain_still_runs_on_the_pre_act_surface(simulated_host_time):
    """Re-presenting the surface the act was aimed at is not an arrival.

    This is the numeric-act snapshot contract: act N resolves against the
    PRE-act rendered snapshot, so handing that same snapshot back as the
    settled outcome would make the caller's next numeric act stale.
    """
    unchanged = MockWaitResult(
        screen={
            "type": "screen_content",
            "screens": ["observatory_hud"],
            "buttons": [
                {"label": "KIT", "screen": "observatory_hud"},
                {"label": "LOG", "screen": "observatory_hud"},
            ],
        },
        transaction={
            "action_nonce": "n1",
            "action_id": 7,
            "transaction_state": "settled",
            "pending": False,
        },
    )
    client = _OverlayToggleWaitClient(unchanged)
    pre = dict(_OVERLAY_TOGGLE_HUB)

    _result, elapsed = _overlay_toggle_settle(client, pre_rendered=pre, timeout=1.0)

    assert client.wait_calls > 1
    assert elapsed >= 1.0


def test_story_entry_start_still_drains_its_opening(simulated_host_time):
    """Start has no post-act controls yet, so the drain must still run."""
    story_only = MockWaitResult(
        events=[{"type": "narration", "text": "The cursor blinks."}],
        transaction={
            "action_nonce": "n1",
            "action_id": 7,
            "transaction_state": "settled",
            "pending": False,
        },
    )
    client = _OverlayToggleWaitClient(
        story_only,
        act_result=_overlay_toggle_overlay_act_result(
            label="Start", interaction_type="nav", wait_after_action=False),
    )
    pre = {"buttons": "--- OTHER ---\n  1: Start\n  2: Load"}

    _result, elapsed = _overlay_toggle_settle(client, pre_rendered=pre, timeout=1.0)

    assert client.wait_calls > 1
    assert elapsed >= 1.0

# ---------------------------------------------------------------------------
# One act-settle policy: evidence -> verdict
# ---------------------------------------------------------------------------
# handle_act used to carry five separate notions of "the act is done".  These
# tests pin the single policy that replaced the post-action timer and the
# story-entry drain's ad-hoc exits, and the subordination of the two remaining
# story drains to it.


def _evidence(**overrides):
    from vnflight import act_settle

    return act_settle._ActSettleEvidence(**overrides)


def test_act_settle_verdict_table():
    """The whole policy, stated once, as a table."""
    from vnflight import act_settle, handlers  # noqa: F401

    done = act_settle._ACT_SETTLE_DONE
    handback = act_settle._ACT_SETTLE_STORY_HANDBACK
    keep_going = act_settle._ACT_SETTLE_CONTINUE
    verdict = act_settle._act_settle_verdict

    # E1 and (E3 or E4 or E6) -> DONE.
    assert verdict(_evidence(bridge_settled=True, decision=True)) == done
    assert verdict(_evidence(bridge_settled=True, surface_changed=True)) == done
    assert verdict(_evidence(bridge_settled=True, terminal=True)) == done

    # Without E1 the same surface is not proof: the successor may still be
    # rendering, so a declared expectation keeps polling.
    assert verdict(_evidence(
        surface_changed=True, rescrape_expected=True)) == keep_going

    # E1 and E2 and not E5 -> DONE (quiet after a post-action sample).
    assert verdict(_evidence(
        bridge_settled=True, post_action_sample=True)) == done
    assert verdict(_evidence(
        bridge_settled=True, post_action_sample=True, story_flowing=True,
        story_entry=True,
    )) == keep_going

    # E1 and E5 continuously for the handback window, with no E3.
    assert verdict(_evidence(
        bridge_settled=True, story_flowing=True, story_entry=True,
        settled_story_seconds=handlers._ACT_STORY_HANDBACK_SECONDS,
    )) == handback
    assert verdict(_evidence(
        bridge_settled=True, story_flowing=True, decision=True,
        settled_story_seconds=handlers._ACT_STORY_HANDBACK_SECONDS,
    )) == done

    # E1 cannot hold during an unbroken burst — the bridge settles only after
    # its own quiet — so the handback also accepts E1' (the APPLIED receipt),
    # and then only while no decision surface is rendered at all.
    assert verdict(_evidence(
        action_applied=True, story_flowing=True, story_entry=True,
        settled_story_seconds=handlers._ACT_STORY_HANDBACK_SECONDS,
    )) == handback
    assert verdict(_evidence(
        action_applied=True, story_flowing=True, story_entry=True,
        pending_surface=True,
        settled_story_seconds=handlers._ACT_STORY_HANDBACK_SECONDS,
    )) == keep_going
    # Applied is not acceptance: nothing hands back before the click ran.
    assert verdict(_evidence(
        story_flowing=True, story_entry=True,
        settled_story_seconds=handlers._ACT_STORY_HANDBACK_SECONDS,
    )) == keep_going

    # The boot lull is not an outcome.  While the bridge itself still says
    # gameplay has not started, "the title screen went away" and "the bridge
    # went quiet after a post-action sample" both describe the START of the
    # opening, not its end -- an act('Start') returned the bare token
    # "starting" in 7.6 s and moved the whole opening onto the next wait().
    assert verdict(_evidence(
        bridge_settled=True, surface_changed=True, story_entry=True,
        pre_gameplay=True,
    )) == keep_going
    assert verdict(_evidence(
        bridge_settled=True, post_action_sample=True, story_entry=True,
        pre_gameplay=True,
    )) == keep_going
    # A decision or an ending IS an outcome wherever it appears.
    assert verdict(_evidence(
        bridge_settled=True, decision=True, pre_gameplay=True)) == done
    assert verdict(_evidence(
        bridge_settled=True, terminal=True, pre_gameplay=True)) == done

    # An act with no declared expectation and no evidence is finished: it has
    # already produced everything it is going to produce.  Polling it is the
    # overlay-toggle stall above.
    assert verdict(_evidence()) == done
    assert verdict(_evidence(story_entry=True)) == keep_going
    assert verdict(_evidence(rescrape_expected=True)) == keep_going
    assert verdict(_evidence(story_flowing=True)) == keep_going
    assert verdict(_evidence(story_flowing=True, story_boundary=True)) == done

    # A pause inside the act's story is not its outcome: the new story text
    # is a changed surface and the bridge has gone quiet, but nothing to
    # answer is on screen yet (Long Live the Queen's week change).
    assert verdict(_evidence(
        bridge_settled=True, surface_changed=True, story_pausing=True)) == keep_going
    assert verdict(_evidence(
        bridge_settled=True, post_action_sample=True, story_pausing=True)) == keep_going
    assert verdict(_evidence(
        bridge_settled=True, decision=True, story_pausing=True)) == done
    assert verdict(_evidence(
        bridge_settled=True, terminal=True, story_pausing=True)) == done


def _paused_story(text="You spend the weekend in the gardens."):
    return {"text": text, "_data": {"story": [{"type": "narration", "text": text}]}}


def test_act_waits_through_a_story_pause_then_hands_back():
    """Silence after the act's story keeps the act open up to the pause bound."""
    from vnflight import act_settle, handlers

    ctx, settle = _settle_observer(
        ScriptedBridgeClient(), pre_surface_sig=("week menu",))
    settle.note_transaction({"transaction_state": "settled"})
    story = _paused_story()
    start = time.monotonic()
    settle.judge(story, now=start)
    # Quiet past the burst window, story on screen, nothing to answer.
    assert settle.judge(story, now=start + 6.0) == handlers._ACT_SETTLE_CONTINUE
    assert not settle.preempts
    # The pause has outlasted its bound: the act ends with what it has.
    assert settle.judge(
        story, now=start + handlers.ACT_STORY_PAUSE_SECONDS + 1.0) == act_settle._ACT_SETTLE_DONE


def test_a_story_pause_ends_on_new_controls_but_not_on_the_hud():
    """Something new to operate ends the pause; buttons shown before the act do not."""
    from vnflight import act_settle, handlers

    hud = [{"label": "History", "actions": ["ShowMenu"]}, {"label": "Save", "actions": ["ShowMenu"]}]
    pre = {"buttons": hud + [{"label": "Visit the Gardens"}]}
    start = time.monotonic()

    def judged(later):
        ctx, settle = _settle_observer(
            ScriptedBridgeClient(), pre_surface_sig=("castle",), pre_rendered=pre)
        settle.note_transaction({"transaction_state": "settled"})
        settle.judge(_paused_story(), now=start)
        return settle.evidence(later, now=start + 6.0).story_pausing

    def shown(render, buttons):
        # A reply carries its buttons at the top and in its data.
        return dict(render, buttons=buttons, _data=dict(render.get("_data") or {}, buttons=buttons))

    # The HUD stays up through the pause; a frame without story is the same pause.
    assert judged(shown(_paused_story(), hud)) is True
    assert judged(shown({"text": ""}, hud)) is True
    # A new game button, a called screen's lone Continue, or a slider is
    # something to answer.
    assert judged(shown(_paused_story(), hud + [{"label": "Walk in the Gardens", "actions": ["Jump"]}])) is False
    assert judged(shown(_paused_story(), [{"label": "Continue", "actions": ["Return"]}])) is False
    assert judged(dict(shown(_paused_story(), hud), input_controls=[
        {"label": "Volume", "operations": ["adjust"]}])) is False
    # Navigation beside other buttons is not.
    assert judged(shown(_paused_story(), hud + [{"label": "Continue", "actions": ["Return"]}])) is True


def test_a_quick_menu_that_appears_with_the_story_does_not_end_its_pause():
    # Hidden on the title, the quick menu shows once the opening plays: it is
    # navigation, not the act's outcome.
    from vnflight import handlers

    quick = [{"label": label, "actions": ["ShowMenu"]} for label in ("History", "Save", "Prefs")]
    ctx, settle = _settle_observer(ScriptedBridgeClient(), pre_surface_sig=("title",),
                                   pre_rendered={"buttons": [{"label": "Start game", "actions": ["Start"]}]})
    settle.note_transaction({"transaction_state": "settled"})
    start = time.monotonic()
    settle.judge(_paused_story(), now=start)
    frame = dict(_paused_story(), buttons=quick, _data=dict(_paused_story()["_data"], buttons=quick))
    assert settle.evidence(frame, now=start + 6.0).story_pausing is True


@pytest.mark.parametrize("names,screen,action,should_wait", [
    (["Save"], "quick_menu", "ShowMenu", True),
    (["Save", "Prefs"], "quick_menu", "ShowMenu", True),
    (["Continue"], "fixture_door", "Return", False),
])
def test_navigation_during_story_ends_the_pause_only_as_a_screens_own_answer(names, screen, action, should_wait):
    from vnflight import act_settle
    _, settle = _settle_observer(
        ScriptedBridgeClient(), pre_surface_sig=("title",),
        pre_rendered={"buttons": [{"label": "Start game", "actions": ["Start"]}]})
    settle.note_transaction({"transaction_state": "settled"})
    start = time.monotonic()
    settle.judge(_paused_story(), now=start)
    buttons = [{"label": name, "screen": screen, "actions": [action]} for name in names]
    frame = _paused_story()
    frame["buttons"] = frame["_data"]["buttons"] = buttons
    result = settle.judge(frame, now=start + 6.0)
    assert (result == act_settle._ACT_SETTLE_CONTINUE) is should_wait, result


def test_folded_screen_text_does_not_extend_a_story_pause():
    from vnflight import handlers

    ctx, settle = _settle_observer(ScriptedBridgeClient(), pre_surface_sig=("terminal",))
    settle.note_transaction({"transaction_state": "settled"})
    start = time.monotonic()
    line = {"type": "narration", "text": "The array hums."}
    for tick in range(40):
        readout = {"type": "narration", "text": "UPTIME 00:%02d" % tick, "source": "screen_text"}
        settle.judge({"text": "x", "_data": {"story": [line, readout]}}, now=start + tick)
    late = {"text": "x", "_data": {"story": [line, {"type": "narration", "text": "UPTIME 00:59",
                                                    "source": "screen_text"}]}}
    assert settle.evidence(late, now=start + handlers.ACT_STORY_PAUSE_SECONDS + 5).story_pausing is False


def test_a_line_held_for_a_click_ends_a_story_pause_on_any_frame():
    from vnflight import handlers

    ctx, settle = _settle_observer(ScriptedBridgeClient(), pre_surface_sig=("castle",))
    settle.note_transaction({"transaction_state": "settled"})
    start = time.monotonic()
    settle.judge(_paused_story(), now=start)
    held = {"text": "", "playback_status": {"auto_advance_requested": False, "pause_reason": None,
                                            "line_awaits_click": True}}
    assert settle.evidence(held, now=start + 6.0).story_pausing is False


def test_changing_screen_text_does_not_extend_a_story_pause():
    """A ticking readout is not story: the pause runs from the last script line."""
    from vnflight import act_settle, handlers

    ctx, settle = _settle_observer(ScriptedBridgeClient(), pre_surface_sig=("terminal",))
    settle.note_transaction({"transaction_state": "settled"})
    start = time.monotonic()
    settle.judge(_paused_story(), now=start)
    later = start + handlers.ACT_STORY_PAUSE_SECONDS + 1.0
    for tick in range(5):
        # Each frame's readout differs; the script line does not.
        frame = dict(_paused_story(), screen_text="UPTIME 00:0{}".format(tick))
        settle.judge(frame, now=later - 4 + tick)
    assert settle.evidence(dict(_paused_story(), screen_text="UPTIME 00:09"),
                           now=later + 1).story_pausing is False


def test_a_start_action_enters_the_story_whatever_its_label():
    """A title button running Start() reads the opening, like "Start" does."""
    from vnflight import handlers

    # As a state read renders it: labels on the buttons, actions on the rows.
    title = {"_data": {
        "buttons": [{"label": "Start game"}, {"label": "Preferences"}],
        "_interactions": [{"display_label": "Start game", "action_names": ["Start"]},
                          {"display_label": "Preferences", "action_names": ["ShowMenu"]}],
    }}
    start = {"resolved_as": "button", "label": "Start game", "interaction_type": "nav"}
    assert handlers._button_runs_start_action(start, title)
    # The target as the agent typed it, while the receipt is still in flight.
    assert handlers._button_runs_start_action({}, title, button_context=True, target="start game")
    assert handlers._button_runs_start_action(
        {"resolved_as": "button", "label": "Begin", "action_names": ["Start"]}, None)
    assert not handlers._button_runs_start_action(
        {"resolved_as": "button", "label": "Preferences", "interaction_type": "nav"}, title)
    assert not handlers._button_runs_start_action(
        {"resolved_as": "choice", "label": "Start game"}, title)
    # Marked, the click takes the story-entry path instead of navigation's.
    assert not handlers._button_action_uses_wait_path(dict(start))
    assert handlers._button_action_uses_wait_path(dict(start, _story_entry=True))


def test_a_story_pause_ends_on_the_decision_or_a_held_line():
    from vnflight import act_settle, handlers

    ctx, settle = _settle_observer(
        ScriptedBridgeClient(), pre_surface_sig=("week menu",))
    settle.note_transaction({"transaction_state": "settled"})
    start = time.monotonic()
    settle.judge(_paused_story(), now=start)
    menu = dict(_paused_story(), pending={"request_id": "week-9", "choices": ["Skills"]})
    assert settle.judge(menu, now=start + 6.0) == act_settle._ACT_SETTLE_DONE

    ctx, settle = _settle_observer(
        ScriptedBridgeClient(), pre_surface_sig=("week menu",))
    settle.note_transaction({"transaction_state": "settled"})
    # Auto-advance off: the line waits for the agent's advance, not a pause.
    held = dict(_paused_story(), playback_status={
        "auto_advance_requested": False, "pause_reason": None, "line_awaits_click": True})
    assert handlers._line_held_for_click(held)
    settle.judge(held, now=start)
    assert settle.evidence(held, now=start + 6.0).story_pausing is False
    assert settle.judge(held, now=start + 6.0) == act_settle._ACT_SETTLE_DONE


def test_post_action_sample_must_be_stamped_after_acceptance():
    """E2 is strict: the pre-act scrape is never the act's outcome."""
    from vnflight import handlers

    is_after = handlers._post_action_sample_is_after

    # Shim queue order: same source, strictly higher source seq.
    assert is_after(
        {"_source_id": "shim-1", "_source_seq": 41},
        source_id="shim-1", source_seq=40, admission_seq=None,
    ) is True
    assert is_after(
        {"_source_id": "shim-1", "_source_seq": 40},
        source_id="shim-1", source_seq=40, admission_seq=None,
    ) is False
    assert is_after(
        {"_source_id": "shim-1", "_source_seq": 39},
        source_id="shim-1", source_seq=40, admission_seq=None,
    ) is False
    # A different source proves nothing about this act's ordering.
    assert is_after(
        {"_source_id": "other", "_source_seq": 999, "_seq": 5},
        source_id="shim-1", source_seq=40, admission_seq=7,
    ) is False

    # Bridge event counter fallback, equally strict.
    assert is_after(
        {"_seq": 8}, source_id=None, source_seq=None, admission_seq=7,
    ) is True
    assert is_after(
        {"_seq": 7}, source_id=None, source_seq=None, admission_seq=7,
    ) is False

    # No anchor, no sample, no proof.
    assert is_after(
        {"_seq": 8}, source_id=None, source_seq=None, admission_seq=None,
    ) is False
    assert is_after(
        None, source_id="shim-1", source_seq=1, admission_seq=1,
    ) is False


def _settle_observer(client, **overrides):
    from vnflight import handlers
    from vnflight.handlers import HandlerContext

    ctx = HandlerContext(client=client)
    options = {
        "pre_surface_sig": None,
        "story_entry": False,
        "rescrape_expected": False,
    }
    options.update(overrides)
    return ctx, handlers._ActSettleObserver(ctx, **options)


def test_settle_loop_returns_on_the_bridge_receipt_and_a_new_surface(monkeypatch, simulated_host_time):
    """(a) An overlay toggle is done the moment E1 and E4 hold.

    Sequence test on a real BridgeClient: the loop must not spend a single
    poll once the bridge has settled the receipt and the rendered surface is
    no longer the one the act was aimed at.
    """
    from vnflight import handlers
    monkeypatch.setitem(globals(), "time", simulated_host_time)

    client = ScriptedBridgeClient()
    pre = dict(_OVERLAY_TOGGLE_HUB)
    ctx, settle = _settle_observer(
        client,
        pre_surface_sig=handlers.rendered_action_surface_signature(pre),
        rescrape_expected=True,
    )
    settle.note_transaction({"transaction_state": "settled"})
    panel = {
        "buttons": _OVERLAY_TOGGLE_PANEL_BUTTONS,
        "_data": {"buttons": [
            {"label": "CLOSE", "screen": "evidence_screen"},
        ]},
    }

    result = {}
    started = time.monotonic()
    out = handlers._settle_act_until_verdict(
        ctx, result, {"timeout": 10}, panel, settle)

    assert out is panel
    assert client.state_reads() == 0, "it polled despite complete evidence"
    assert time.monotonic() - started < 1.0


def test_settle_loop_keeps_polling_while_the_surface_is_the_pre_act_one(monkeypatch, simulated_host_time):
    """The numeric-act snapshot contract, inside the new loop.

    Re-presenting the surface the act was aimed at is not an arrival, so a
    settled receipt alone must not end the act.
    """
    from vnflight import handlers
    monkeypatch.setitem(globals(), "time", simulated_host_time)

    client = ScriptedBridgeClient()
    pre = dict(_OVERLAY_TOGGLE_HUB)
    ctx, settle = _settle_observer(
        client,
        pre_surface_sig=handlers.rendered_action_surface_signature(pre),
        rescrape_expected=True,
    )
    settle.note_transaction({"transaction_state": "settled"})

    result = {}
    started = time.monotonic()
    handlers._settle_act_until_verdict(
        ctx, result, {"timeout": 1.0}, dict(pre), settle)

    assert client.state_reads() > 0
    assert time.monotonic() - started >= 1.0


@pytest.mark.parametrize("override,done", [
    ({}, True), ({"wait_after_action": None}, True),
    ({"story_entry": None}, True),
    ({"wait_after_action": None, "story_entry": None}, True),
    ({"transaction_state": "applied"}, False),
    ({"settled_by": "quiet"}, False), ({"story_entry": True}, False),
    ({"wait_after_action": True}, False), ({"interaction_type": "choice"}, False),
])
def test_identical_title_navigation_uses_execution_receipt(monkeypatch, simulated_host_time, override, done):
    from vnflight import handlers
    from vnflight.act_settle import _ACT_SETTLE_DONE
    monkeypatch.setitem(globals(), "time", simulated_host_time)
    client = ScriptedBridgeClient()
    client._last_gameplay_seen = False
    page = {"buttons": [{"label": ">", "screen": "menu"},
                        {"label": "Return", "screen": "menu"}]}
    ctx, settle = _settle_observer(client,
        pre_surface_sig=handlers.rendered_action_surface_signature(page),
        rescrape_expected=True)
    receipt = dict(transaction_state="settled", settled_by="navigation_completed",
                   resolved_as="button", interaction_type="nav",
                   wait_after_action=False, story_entry=False)
    receipt.update(override)
    settle.note_transaction(receipt)
    assert (settle.judge(page) == _ACT_SETTLE_DONE) is done
    if done:
        started = time.monotonic()
        assert handlers._settle_act_until_verdict(
            ctx, {}, {"timeout": 10}, page, settle) is page
        assert time.monotonic() - started < 1
        assert client.state_reads() == 0


@pytest.mark.parametrize("completed", [False, True])
@pytest.mark.parametrize("annotations", [
    {}, {"wait_after_action": None, "story_entry": None},
    {"wait_after_action": False, "story_entry": False},
])
def test_screen_settle_recognizes_identical_navigation_after_execution(monkeypatch, simulated_host_time, completed, annotations):
    from vnflight import handlers
    monkeypatch.setitem(globals(), "time", simulated_host_time)
    client = ScriptedBridgeClient()
    ctx, _ = _settle_observer(client)
    page = {"buttons": [">", "Return"], "_data": {"buttons": []}}
    probes = []
    def receipt(nonce, timeout):
        probes.append(nonce)
        return dict(transaction_state="settled" if completed and len(probes) > 1 else "applied",
                    settled_by="navigation_completed", resolved_as="button",
                    interaction_type="nav", **annotations)
    monkeypatch.setattr(client, "action_transaction", receipt)
    monkeypatch.setattr(_act_settle_handlers, "handle_state", lambda *a: page)
    started = time.monotonic()
    result = handlers._wait_for_rendered_state_change(ctx,
        handlers._state_signature(page), {}, timeout=2, settle_delay=0.1,
        navigation_nonce="page")
    elapsed = time.monotonic() - started
    assert result is page
    assert set(probes) == {"page"}
    assert (elapsed < 1.5) is completed


def test_quiet_after_a_post_action_sample_returns_without_a_timer(monkeypatch, simulated_host_time):
    """(d) E1 and E2 and not E5 is a complete answer -- no 3/5/8 s wait."""
    from vnflight import handlers
    monkeypatch.setitem(globals(), "time", simulated_host_time)

    client = ScriptedBridgeClient(state={"game_state": {
        "_source_id": "shim-1", "_source_seq": 41, "_seq": 41,
    }})
    ctx, settle = _settle_observer(client, rescrape_expected=True)
    settle.note_transaction({
        "transaction_state": "settled",
        "_source_id": "shim-1",
        "_source_seq": 40,
    })

    started = time.monotonic()
    handlers._settle_act_until_verdict(ctx, {}, {"timeout": 10}, {}, settle)
    elapsed = time.monotonic() - started

    assert settle.anchored is True
    assert client.state_reads() == 0
    assert elapsed < 1.0

    # And the same act with only the PRE-act sample available keeps polling:
    # nothing proves the click was observed yet.
    stale = ScriptedBridgeClient(state={"game_state": {
        "_source_id": "shim-1", "_source_seq": 40, "_seq": 40,
    }})
    ctx, settle = _settle_observer(stale, rescrape_expected=True)
    settle.note_transaction({
        "transaction_state": "settled",
        "_source_id": "shim-1",
        "_source_seq": 40,
    })
    started = time.monotonic()
    handlers._settle_act_until_verdict(ctx, {}, {"timeout": 1.0}, {}, settle)

    assert time.monotonic() - started >= 1.0


def test_story_entry_hands_the_story_back_and_the_next_wait_continues(
    monkeypatch,
):
    """(b) A story that will not stop is handed back, not held onto.

    Sequence test on a real BridgeClient: the act returns the story so far
    with ``story_continues`` and the agent-facing hint, and a plain wait then
    continues from the same cursor -- no duplicated line, no gap.
    """
    patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
    from scripted_game import install_virtual_host_clock
    from vnflight import act_settle, handlers, settle as settle_mod

    clock = install_virtual_host_clock(monkeypatch)
    monkeypatch.setitem(globals(), "time", clock)

    # All bindings: the verdict rule reads act_settle's copy, the observer's
    # handback clock reads settle's copy.
    monkeypatch.setattr(handlers, "_ACT_STORY_HANDBACK_SECONDS", 2.0)
    monkeypatch.setattr(act_settle, "_ACT_STORY_HANDBACK_SECONDS", 2.0)
    monkeypatch.setattr(settle_mod, "_ACT_STORY_HANDBACK_SECONDS", 2.0)

    client = ScriptedBridgeClient()
    ctx, settle = _settle_observer(client, story_entry=True)
    settle.note_transaction({"transaction_state": "settled"})

    active = [True]
    emitted = []
    seq = [100]

    def emit_next():
        if not active[0]:
            return
        seq[0] += 1
        emitted.append(seq[0])
        client.push_events({
            "type": "narration",
            "text": "Line {}.".format(seq[0]),
            "_seq": seq[0],
        })
        clock.after(0.2, emit_next)

    emit_next()
    try:
        result = {}
        started = time.monotonic()
        handlers._settle_act_until_verdict(
            ctx, result, {"timeout": 45}, {}, settle)
        elapsed = time.monotonic() - started
        assert settle.story_handback is True
        assert elapsed < 30.0, "it held the act open for the whole budget"

        handlers._mark_act_story_continues(result)
        assert result["story_continues"] is True
        assert act_settle.act_story_handback_hint() in result["warning"]
        assert "call wait()" in handlers.render_tool_result_text(result)

        act_lines = [
            line for line in str(result.get("text") or "").splitlines()
            if line.strip()
        ]
        assert act_lines, "the story so far must be returned, not withheld"

        continuation = handlers.handle_wait(ctx, {"timeout": 2})
    finally:
        active[0] = False

    wait_lines = [
        line for line in str(continuation.get("text") or "").splitlines()
        if line.strip()
    ]
    assert wait_lines, "the wait must continue the same story"
    # No duplicate: the handback consumed exactly what it rendered.
    assert not set(act_lines) & set(wait_lines)
    # No gap: the wait resumes on the line after the act's last one.
    last_act = int(act_lines[-1].split()[-1].strip("."))
    first_wait = int(wait_lines[0].split()[-1].strip("."))
    assert first_wait == last_act + 1


def test_unbroken_burst_hands_back_without_waiting_for_the_bridge_settle(
    monkeypatch,
):
    """The handback must fire during the burst itself.

    The bridge calls a transaction settled only after _ACTION_SETTLE_GRACE
    (0.75 s) of quiet, and these blocks emit roughly every two seconds, so E1
    is false for exactly as long as the burst runs.  Gated on E1 the handback
    could never fire in the case it exists for: in recorded runs, 54 acts sat
    to the 60 s deadline and took the legacy "still settling" return instead,
    for every agent, deterministic on Marcus's "48 hours" beat.

    Sequence test on a real BridgeClient: the receipt never settles, and the
    act must still hand back within a couple of seconds of the bound.
    """
    from scripted_game import install_virtual_host_clock
    from vnflight import act_settle, handlers, settle as settle_mod

    clock = install_virtual_host_clock(monkeypatch)
    monkeypatch.setitem(globals(), "time", clock)

    monkeypatch.setattr(handlers, "_ACT_STORY_HANDBACK_SECONDS", 3.0)
    monkeypatch.setattr(act_settle, "_ACT_STORY_HANDBACK_SECONDS", 3.0)
    monkeypatch.setattr(settle_mod, "_ACT_STORY_HANDBACK_SECONDS", 3.0)

    client = ScriptedBridgeClient()
    ctx, settle = _settle_observer(client, story_entry=True)
    # APPLIED, never settled — the burst keeps the bridge's quiet window open.
    settle.note_transaction({
        "action_nonce": "n1", "action_id": 7,
        "transaction_state": "applied", "pending": True,
    })
    assert settle.evidence({}).bridge_settled is False

    active = [True]
    seq = [100]

    def emit_next():
        if not active[0]:
            return
        seq[0] += 1
        client.push_events({
            "type": "narration",
            "text": "Line {}.".format(seq[0]),
            "_seq": seq[0],
        })
        clock.after(0.4, emit_next)

    emit_next()
    try:
        result = {}
        # The act's own first wait has already rendered a line by the time the
        # settle loop runs, exactly as _settle_wait_after_action arranges.
        opening = {"text": "Line 100."}
        started = time.monotonic()
        handlers._settle_act_until_verdict(
            ctx, result, {"timeout": 45}, opening, settle)
        elapsed = time.monotonic() - started
    finally:
        active[0] = False

    assert settle.story_handback is True, (
        "an unbroken burst never reached the handback"
    )
    # The constant must mean what a latency-sizing reader expects: handbacks
    # once landed at a median 31 s against a 20 s constant because the
    # loop polled in 5 s chunks.
    assert elapsed < handlers._ACT_STORY_HANDBACK_SECONDS + 2.0, elapsed
    handlers._mark_act_story_continues(result)
    assert result["story_continues"] is True
    # The numeric-act contract: story only, no numbers to answer.
    assert not result.get("pending")
    assert str(result.get("text") or "").strip()


def test_start_does_not_finish_in_the_boot_lull(monkeypatch, simulated_host_time):
    """act('Start') returned "starting" in 7.6 s.

    Clicking Start changes the surface immediately and the bridge settles in
    the quiet before the opening begins, so the story-entry guard's own
    evidence pair fired at the START of the opening.  The bridge's
    ``gameplay_seen`` is the flag that tells those apart, and every /state
    read already carries it.

    Sequence test on a real BridgeClient: while the bridge says gameplay has
    not started the act keeps polling; once it has, the same evidence ends it.
    """
    from vnflight import handlers
    monkeypatch.setitem(globals(), "time", simulated_host_time)

    client = ScriptedBridgeClient()
    pre = {"buttons": "  1: Start"}
    ctx, settle = _settle_observer(
        client,
        pre_surface_sig=handlers.rendered_action_surface_signature(pre),
        story_entry=True,
    )
    settle.note_transaction({"transaction_state": "settled"})
    in_game = {
        "buttons": "--- OTHER ---\n  1: Continue",
        "_data": {"buttons": [{"label": "Continue", "screen": "say"}]},
    }

    client._last_gameplay_seen = False
    started = time.monotonic()
    handlers._settle_act_until_verdict(
        ctx, {}, {"timeout": 1.0}, in_game, settle)
    assert time.monotonic() - started >= 1.0, (
        "the act returned inside the boot lull"
    )

    client._last_gameplay_seen = True
    started = time.monotonic()
    handlers._settle_act_until_verdict(
        ctx, {}, {"timeout": 10}, in_game, settle)
    assert time.monotonic() - started < 1.0

    # And the block is bounded: a run that never publishes gameplay must not
    # hold the act open past the pre-gameplay window.
    from vnflight import settle as settle_mod
    monkeypatch.setattr(settle_mod, "_ACT_PRE_GAMEPLAY_WAIT_SECONDS", 0.0)
    client._last_gameplay_seen = False
    settle._pre_gameplay_since = None
    assert settle.evidence(in_game).pre_gameplay is False


@pytest.mark.parametrize("fmt", ["text", "json"])
def test_stats_only_running_wait_explains_how_to_continue(fmt, monkeypatch):
    patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
    from vnflight import handlers

    client = MockClient()
    client._state = {"status": "running"}
    client._game_state = {"stats": {"time_remaining": 210}, "interactions": []}
    ctx = handlers.HandlerContext(client=client)
    result = handlers.handle_wait(ctx, {"format": fmt})
    assert "call wait() to continue" in result.get("warning", "")
    assert not result.get("story_continues")
    assert len([c for c in client.calls if c[0] == "wait"]) == 1


@pytest.mark.parametrize("status", ["ended", "disconnected", "unknown"])
def test_empty_wait_does_not_claim_progress_without_running_game(status):
    from vnflight import handlers

    client = MockClient()
    client._state = {"status": status}
    result = handlers.handle_wait(handlers.HandlerContext(client=client), {})
    assert "No new dialogue or decision yet" not in result.get("warning", "")


@pytest.mark.parametrize("boundary", ["story", "choice", "ended", "interrupted"])
def test_empty_wait_guidance_does_not_override_other_outcomes(boundary):
    from vnflight import handlers

    client = MockClient()
    client._game_state = {"interactions": []}
    if boundary == "story":
        client._wait_result.events = [{"type": "narration", "text": "The thread resumes."}]
    elif boundary == "choice":
        client._game_state = _choice_game_state(["Read the thread", "Leave"])
    elif boundary == "ended":
        client._wait_result.stream_closed = True
        client._state = {"status": "ended"}
    else:
        client._wait_result.interrupted = True
    result = handlers.handle_wait(handlers.HandlerContext(client=client), {})
    assert "No new dialogue or decision yet" not in result.get("warning", "")


def test_a_long_opening_hands_back_instead_of_blocking_the_wait(monkeypatch):
    """The boot-lull block, second half: it moved into wait().

    Before the start fix, recorded runs had zero slow waits in 114; after it,
    41 of 150 waits sat in a 55-61 s cluster, most returning no menu.
    wait() had no handback of its own, so a
    long opening simply held it to its full budget.
    """
    patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
    from scripted_game import install_virtual_host_clock
    from vnflight import act_settle, handlers, settle as settle_mod

    clock = install_virtual_host_clock(monkeypatch)
    monkeypatch.setitem(globals(), "time", clock)

    monkeypatch.setattr(handlers, "_ACT_STORY_HANDBACK_SECONDS", 2.0)
    monkeypatch.setattr(act_settle, "_ACT_STORY_HANDBACK_SECONDS", 2.0)
    monkeypatch.setattr(settle_mod, "_ACT_STORY_HANDBACK_SECONDS", 2.0)

    client = ScriptedBridgeClient()
    ctx = handlers.HandlerContext(client=client)
    active = [True]
    seq = [100]

    def emit_next():
        if not active[0]:
            return
        seq[0] += 1
        client.push_events({
            "type": "narration",
            "text": "Line {}.".format(seq[0]),
            "_seq": seq[0],
        })
        clock.after(0.3, emit_next)

    emit_next()
    try:
        started = time.monotonic()
        first = handlers.handle_wait(ctx, {"timeout": 30})
        elapsed = time.monotonic() - started
        second = handlers.handle_wait(ctx, {"timeout": 5})
    finally:
        active[0] = False

    assert elapsed < 8.0, elapsed
    assert first.get("story_continues") is True
    assert act_settle.act_story_handback_hint() in first["warning"]
    first_lines = [
        line for line in str(first.get("text") or "").splitlines()
        if line.strip().startswith("Line ")
    ]
    second_lines = [
        line for line in str(second.get("text") or "").splitlines()
        if line.strip().startswith("Line ")
    ]
    assert first_lines and second_lines
    # Nothing consumed early: no duplicate across the seam, and no gap.
    assert not set(first_lines) & set(second_lines)
    last_first = int(first_lines[-1].split()[-1].strip("."))
    first_second = int(second_lines[0].split()[-1].strip("."))
    assert first_second == last_first + 1


# ---------------------------------------------------------------------------
# The numeric binding follows the RENDER
# ---------------------------------------------------------------------------

_RENDER_BINDING_MENU_A = [
    "I authorized ARIA to search your partition.",
    "ARIA flagged an anomaly during a security sweep.",
    "Marcus, sit down.",
]
_RENDER_BINDING_MENU_B = [
    "Even if you're right, you can't just flip the switch.",
    "You sound like a terrorist justifying a bombing.",
    "Maybe you have a point.",
]


def _choice_game_state(labels):
    """A live game_state whose interactions are a numbered choice menu."""
    return {
        "interactions": [
            {"source": "choice", "type": "choice", "index": index,
             "display_label": label, "disabled": False,
             "action_strs": ["ChoiceReturn({})".format(index)]}
            for index, label in enumerate(labels, 1)
        ],
    }


def _publish_pending_on_authoritative_read(client, pending):
    """Publish ``pending_request`` on the next /state read that is not a poll.

    ``poll()`` sends ``since``; the composition's authoritative read does not.
    A menu that registers between the drain's last poll and that read is
    exactly the live window this defect lives in.
    """
    original = client._get

    def patched(path, params=None, timeout=5.0):
        if path == "/state" and not (params or {}).get("since"):
            client.script_state["pending_request"] = dict(pending)
        return original(path, params, timeout)

    client._get = patched


def _render_first_menu(handlers, ctx, client):
    """Play up to the point where the caller has been shown menu A."""
    client.script_state["pending_request"] = {
        "type": "choice_request", "id": "menu-a", "choices": list(_RENDER_BINDING_MENU_A),
    }
    client.script_state["game_state"] = _choice_game_state(_RENDER_BINDING_MENU_A)
    client.push_events({"type": "choice_request", "id": "menu-a",
                        "choices": list(_RENDER_BINDING_MENU_A), "_seq": 1})
    rendered = handlers.handle_wait(ctx, {"timeout": 1})
    assert _RENDER_BINDING_MENU_A[0] in rendered["pending"]
    assert client.last_request_id == "menu-a"
    # Menu A is answered; the successor has not registered yet.
    client.script_state["pending_request"] = None
    client.script_state["game_state"] = {"interactions": []}
    client.push_events(
        {"type": "choice_resolved", "request_id": "menu-a",
         "label": _RENDER_BINDING_MENU_A[0], "_seq": 2},
        {"type": "narration", "text": "Marcus does not sit down.", "_seq": 3},
    )
    story = handlers.handle_wait(ctx, {"timeout": 1})
    assert not story.get("pending")
    # The binding is still the CONSUMED menu: _remember_pending only moves
    # when a read observes a pending, and no read did.
    assert client.last_request_id == "menu-a"


def test_the_menu_a_handback_wait_rendered_is_what_the_next_act_binds_to():
    """A recorded stale-binding refusal, reproduced end to end.

    The successor menu registered 0.25 s before the wait composed its answer,
    so the drain never carried a choice_request row and the decision was built
    from the live game_state rows instead.  That synthesis carries ``id: ""``
    (``format._pending_from_choice_interactions``), which short-circuited the
    reconciliation that would have named it -- the agent was shown menu B while
    the numeric binding still named the consumed menu A.  ``act('3')`` was then
    refused for "the state changed since you last looked", quoting the OLD menu
    in ``rendered_choices`` and the new one in ``current_choices``.  The
    identical retry was accepted.

    Sequence test on a real BridgeClient: the menu the wait RENDERED is the one
    the next numeric act replies to.
    """
    from vnflight import handlers

    client = ScriptedBridgeClient()
    ctx = handlers.HandlerContext(client=client)
    _render_first_menu(handlers, ctx, client)

    # Menu B is on screen (live choice rows) and registers with the bridge
    # between the drain's last poll and the composition's authoritative read.
    client.script_state["game_state"] = _choice_game_state(_RENDER_BINDING_MENU_B)
    client.push_events({"type": "narration", "text": "He looks up.",
                        "_seq": 4})
    _publish_pending_on_authoritative_read(client, {
        "type": "choice_request", "id": "menu-b", "choices": list(_RENDER_BINDING_MENU_B),
    })

    rendered = handlers.handle_wait(ctx, {"timeout": 1})

    assert _RENDER_BINDING_MENU_B[2] in rendered["pending"], "menu B was not rendered"
    assert client.last_request_id == "menu-b"
    assert client.last_choices == _RENDER_BINDING_MENU_B
    assert isinstance(client.last_actionable_snapshot, dict)

    result = handlers.handle_act(ctx, {"target": "3", "wait": False})

    assert not result.get("_stale_numeric_act"), result
    assert "error" not in result, result


def test_a_menu_drained_as_an_event_binds_even_if_the_state_read_fails():
    """The other lag shape: the successor arrives on the event lane.

    ``_latest_pending_request_event`` renders a choice_request row the drain
    carried, and the composition's /state read is what would otherwise update
    the client's cache.  When that read fails (a saturated bridge answers
    non-200), the caller still receives the menu -- so the render, not the
    read, has to be what the next numeric act binds to.
    """
    from vnflight import handlers

    client = ScriptedBridgeClient()
    ctx = handlers.HandlerContext(client=client)
    _render_first_menu(handlers, ctx, client)

    client.push_events({"type": "choice_request", "id": "menu-b",
                        "choices": list(_RENDER_BINDING_MENU_B), "_seq": 4})
    # Publishing a request changes the bridge's authority in the same critical
    # section as its event. Only the later composition read fails here.
    client.script_state["pending_request"] = {
        "type": "choice_request", "id": "menu-b", "choices": list(_RENDER_BINDING_MENU_B)}
    client.script_state["game_state"] = _choice_game_state(_RENDER_BINDING_MENU_B)
    original_get = client._get

    def fail_authoritative_reads(path, params=None, timeout=5.0):
        if path == "/state" and not (params or {}).get("since"):
            return 503, None
        return original_get(path, params, timeout)

    client._get = fail_authoritative_reads
    rendered = handlers.handle_wait(ctx, {"timeout": 1})
    client._get = original_get

    assert _RENDER_BINDING_MENU_B[2] in rendered["pending"], "menu B was not rendered"
    assert client.last_request_id == "menu-b"
    assert client.last_choices == _RENDER_BINDING_MENU_B

    client.script_state["pending_request"] = {
        "type": "choice_request", "id": "menu-b", "choices": list(_RENDER_BINDING_MENU_B),
    }
    result = handlers.handle_act(ctx, {"target": "2", "wait": False})

    assert not result.get("_stale_numeric_act"), result
    assert "error" not in result, result


def test_state_binds_the_numbered_menu_it_rendered():
    """state() is a render path too: what it shows is what act N replies to."""
    from vnflight import handlers

    client = ScriptedBridgeClient()
    ctx = handlers.HandlerContext(client=client)
    _render_first_menu(handlers, ctx, client)

    client.script_state["pending_request"] = {
        "type": "choice_request", "id": "menu-b", "choices": list(_RENDER_BINDING_MENU_B),
    }
    client.script_state["game_state"] = _choice_game_state(_RENDER_BINDING_MENU_B)

    rendered = handlers.handle_state(ctx, {"brief": False})

    assert _RENDER_BINDING_MENU_B[0] in rendered["pending"]
    assert client.last_request_id == "menu-b"
    assert client.last_choices == _RENDER_BINDING_MENU_B

    result = handlers.handle_act(ctx, {"target": "1", "wait": False})

    assert not result.get("_stale_numeric_act"), result
    assert "error" not in result, result


def test_a_genuinely_renumbered_menu_is_still_refused():
    """The guard is not loosened: a real decision change still refuses.

    A recorded refusal of this shape was correct -- a row had vanished and
    everything
    below it renumbered.  Recording the render must not turn that into an
    accept.
    """
    from vnflight import handlers

    client = ScriptedBridgeClient()
    ctx = handlers.HandlerContext(client=client)
    _render_first_menu(handlers, ctx, client)

    client.script_state["pending_request"] = {
        "type": "choice_request", "id": "menu-b", "choices": list(_RENDER_BINDING_MENU_B),
    }
    client.script_state["game_state"] = _choice_game_state(_RENDER_BINDING_MENU_B)
    rendered = handlers.handle_wait(ctx, {"timeout": 1})
    assert _RENDER_BINDING_MENU_B[0] in rendered["pending"]
    assert client.last_request_id == "menu-b"

    # The world moves on without the agent looking again: a different menu,
    # with a different first row, is what index 1 now means.
    replaced = ["Call the mainland now.", "Wait for the storm to pass."]
    client.script_state["pending_request"] = {
        "type": "choice_request", "id": "menu-c", "choices": list(replaced),
    }
    client.script_state["game_state"] = _choice_game_state(replaced)

    result = handlers.handle_act(ctx, {"target": "1", "wait": False})

    assert result["_stale_numeric_act"] is True
    assert "displayed choices changed" in result["error"]
    assert result["stale_details"]["rendered_request_id"] == "menu-b"
    assert result["stale_details"]["current_request_id"] == "menu-c"
    assert result["stale_details"]["rendered_choices"] == _RENDER_BINDING_MENU_B


# ---------------------------------------------------------------------------
# Adapter game: the pacing-deferred-activation resync race
#
# The shim renders a menu, pushes its choice_request to the bridge/agent, and
# then (see vnflight.rpy _compute_pacing_delay / the menu wrapper's
# "_pacing_delay > 0" branch) DEFERS arming local choice-resolution
# (_vnf_request.request_id/value_map) until a user-pacing delay elapses.
# An act() landing in that window used to fall straight into "No active
# choice request for choice resolution" even though nothing about the menu
# had changed -- a recorded adapter-game bridge log shows 157/767 command_results
# (20.5%) hit exactly this, and 156/157 of the shim's own resync replies came
# back "Restored local choice state" (the SAME pending request id restored,
# never a new/different one) -- proof this was always the deferred-pacing
# race, not a genuinely moved menu, a sidebar re-render, or an orphaned
# choice.  These two tests pin that shape end to end on a real BridgeClient:
# the "before" test reproduces the fail+resync+retry recovery exactly as the
# unfixed shim produces it (3 shim-side commands for one agent-visible act);
# the "after" test is what the fixed shim (vnflight.rpy _vnf_cmd_act firing
# the deferred activation inline instead of failing closed) collapses it to
# -- a single command, same outcome.
# ---------------------------------------------------------------------------

_PACING_GATE_MENU = ["I approach the gate slowly."]


def _render_pacing_gate_menu(handlers, ctx, client):
    """Play up to the point where the single-choice 'continue' menu, the
    dominant shape in the recorded sample (63/157 fails), is on screen."""
    client.script_state["pending_request"] = {
        "type": "choice_request", "id": "menu-gate",
        "choices": list(_PACING_GATE_MENU),
    }
    client.script_state["game_state"] = _choice_game_state(_PACING_GATE_MENU)
    client.push_events({"type": "choice_request", "id": "menu-gate",
                        "choices": list(_PACING_GATE_MENU), "_seq": 1})
    rendered = handlers.handle_wait(ctx, {"timeout": 1})
    assert _PACING_GATE_MENU[0] in rendered["pending"]
    assert client.last_request_id == "menu-gate"


def test_pacing_deferred_activation_reproduces_the_dominant_resync_trigger():
    """Before the fix: act fails on the deferred-pacing window, resync
    restores the SAME request id ("Restored local choice state" -- never a
    new one), the retry lands -- 2 extra shim round trips for a menu that
    never moved, but dup-not-drop and the eventual outcome hold.
    """
    from vnflight import handlers

    client = ScriptedBridgeClient()
    ctx = handlers.HandlerContext(client=client)
    _render_pacing_gate_menu(handlers, ctx, client)

    posted = []
    next_seq = [2]

    def post_handler(path, data):
        if path != "/command":
            return None
        posted.append(dict(data))
        name = data.get("name")
        act_attempts = sum(1 for p in posted if p.get("name") == "act")
        if name == "act" and act_attempts == 1:
            # The shim's local activation is still deferred for
            # user-pacing (_compute_pacing_delay); the menu itself has
            # not changed, but _vnf_request isn't armed yet.
            return 200, {
                "action_nonce": data.get("nonce"),
                "transaction_state": "failed",
                "error": "No active choice request for choice resolution",
            }
        if name == "resync":
            nonce = data["nonce"]
            assert "nonce" not in (data.get("args") or {})
            client.push_events({
                "type": "command_result", "command": "resync",
                "nonce": nonce, "success": True,
                "message": "Restored local choice state",
                "_seq": next_seq[0],
            })
            next_seq[0] += 1
            return 200, {"ok": True}
        if name == "act" and act_attempts == 2:
            # Retry resolves against the exact same request -- no
            # reissued_from_request_id, no new_request_id anywhere.
            return 200, {
                "action_nonce": data.get("nonce"),
                "transaction_state": "settled",
                "resolved_as": "choice",
                "label": _PACING_GATE_MENU[0],
                "index": 1,
            }
        return None

    client.post_handler = post_handler

    result = handlers.handle_act(ctx, {"target": "1", "wait": False})

    assert _result_succeeded_helper(result)
    assert result["_resynced_before_act"] is True
    assert result["_original_error"].startswith("No active choice request")
    assert result["resolved_as"] == "choice"
    assert result["label"] == _PACING_GATE_MENU[0]

    act_posts = [p for p in posted if p.get("name") == "act"]
    resync_posts = [p for p in posted if p.get("name") == "resync"]
    assert len(act_posts) == 2, "exactly one retry -- no runaway, no drop"
    assert len(resync_posts) == 1
    # dup-not-drop: the two act attempts carried different nonces (the
    # failed one is retired, never double-counted as a committed choice).
    assert act_posts[0]["nonce"] != act_posts[1]["nonce"]


def test_pacing_fix_collapses_resync_round_trip_to_a_single_act():
    """After the fix: the shim arms the deferred pacing activation inline
    when act() lands inside the window instead of failing closed, so the
    first (and only) act succeeds -- one shim command instead of three,
    same resolved choice, same dup-not-drop guarantees untouched.
    """
    from vnflight import handlers

    client = ScriptedBridgeClient()
    ctx = handlers.HandlerContext(client=client)
    _render_pacing_gate_menu(handlers, ctx, client)

    posted = []

    def post_handler(path, data):
        if path != "/command":
            return None
        posted.append(dict(data))
        if data.get("name") == "act":
            return 200, {
                "action_nonce": data.get("nonce"),
                "transaction_state": "settled",
                "resolved_as": "choice",
                "label": _PACING_GATE_MENU[0],
                "index": 1,
            }
        return None

    client.post_handler = post_handler

    result = handlers.handle_act(ctx, {"target": "1", "wait": False})

    assert _result_succeeded_helper(result)
    assert not result.get("_resynced_before_act")
    assert result["resolved_as"] == "choice"
    assert result["label"] == _PACING_GATE_MENU[0]

    assert len(posted) == 1, (
        "the fixed shim needs exactly one command where the race needed "
        "three (act, resync, act) -- this is the latency saving"
    )
    assert posted[0]["name"] == "act"


def _result_succeeded_helper(result):
    transaction_state = result.get("transaction_state")
    if transaction_state:
        return transaction_state not in {"failed", "rejected"}
    return bool(result.get("success", result.get("ok")))


def test_a_rendered_menu_blocks_the_applied_only_handback():
    """The relaxed arm may never re-present a surface as a successor.

    With the receipt applied but not settled, a rendered decision surface --
    stale or fresh -- keeps the act polling.  Only a story-only render, which
    carries no numbers at all, may be handed back on E1' alone.
    """
    from vnflight import act_settle, handlers

    client = ScriptedBridgeClient()
    ctx, settle = _settle_observer(client, story_entry=True)
    settle.note_transaction({"transaction_state": "applied"})
    rendered = {
        "text": "The lights flicker twice.",
        "pending": "--- CHOICE REQUIRED ---\n  1: Stay",
        "_pending_raw": {"id": "menu-1", "choices": ["Stay"]},
    }
    settle.judge(rendered)
    evidence = settle.evidence(rendered)
    evidence.settled_story_seconds = act_settle._ACT_STORY_HANDBACK_SECONDS
    evidence.story_flowing = True
    # A STALE menu: E3 is false (it is the surface the act was aimed at), so
    # only pending_surface stands between the relaxed arm and a re-present.
    evidence.decision = False
    assert evidence.pending_surface is True

    assert act_settle._act_settle_positive_verdict(evidence) is None

    evidence.pending_surface = False
    assert act_settle._act_settle_positive_verdict(evidence) == (
        act_settle._ACT_SETTLE_STORY_HANDBACK
    )


# ---------------------------------------------------------------------------
# The choice act's own scoped receipt drain
# ---------------------------------------------------------------------------
#
# A choice resolution's receipt settles only on a successor request, a game
# end, or fifteen seconds of attributed silence (the bridge's
# _ACTION_CHOICE_ATTRIBUTED_OUTCOME_SETTLE_GRACE; the structural screen
# boundary is deliberately suppressed for choice resolutions).  An unbroken
# narration burst therefore keeps _wait_action_transaction polling for the
# WHOLE act budget, and everything that could hand the story back -- the two
# drains, _settle_act_until_verdict, the _ActSettleObserver -- is constructed
# only AFTER it returns.  Recorded runs had 56 acts go to the 60 s deadline
# with the legacy "still settling" banner, all of them numeric story choices,
# every agent on Marcus's "48 hours" beat.

_CHOICE_HANDOFF_PRE_ACT_MENU = {
    "pending": (
        "--- CHOICE REQUIRED ---\n"
        "  1: “You’re right. We file the report.”\n"
        "  2: “Not yet. Give me 48 hours.”"
    ),
    "_pending_raw": {
        "id": "menu-1",
        "choices": [
            "“You’re right. We file the report.”",
            "“Not yet. Give me 48 hours.”",
        ],
    },
}


def _choice_handoff_scoped_choice_receipt():
    """The receipt shape a choice act gets while its burst is still running."""
    return {
        "action_nonce": "n1",
        "action_id": 7,
        "transaction_state": "applied",
        "pending": True,
        "resolved_as": "choice",
        "resolved_label": "“Not yet. Give me 48 hours.”",
        "delivery_end": 100,
        # The act's OWN resolution leads the scoped stream.  On a plain wait
        # this row is a boundary; here it is a receipt and must not disarm
        # the hand-back.
        "events": [{
            "type": "choice_resolved",
            "text": "“Not yet. Give me 48 hours.”",
            "_seq": 100,
            "action_id": 7,
        }],
    }


def _choice_handoff_act_params(issued_at, timeout=60.0):
    return {
        "timeout": timeout,
        "action_nonce": "n1",
        "_result_deadline": issued_at + timeout,
        "_act_issued_at": issued_at,
    }


def _choice_handoff_settle(ctx, result, params):
    from vnflight import handlers

    handlers._settle_wait_after_action(
        ctx,
        result,
        params,
        button_context=False,
        pre_state_sig=None,
        pre_rendered=_CHOICE_HANDOFF_PRE_ACT_MENU,
        pre_visible_sig=handlers._visible_output_signature(_CHOICE_HANDOFF_PRE_ACT_MENU),
        pre_pending_id="menu-1",
        pre_was_button_only=False,
        acted_request_id="menu-1",
    )


def _choice_handoff_story_lines(text):
    return [
        line.strip() for line in str(text or "").splitlines()
        if line.strip().startswith("Line ")
    ]


def test_numeric_choice_into_a_long_burst_hands_back_from_the_scoped_drain(
    monkeypatch,
):
    """A choice act must hand back like a story entry.

    Sequence test on a real BridgeClient: the receipt never settles and the
    burst never pauses, so before the fix the scoped drain owned the entire
    act budget and the act returned at 60.0 s with the legacy settling banner
    and no menu.  It must now return at the hand-back bound with the story so
    far, ``story_continues``, the hint, and NO numbered menu -- the pre-act
    menu is consumed and no successor is claimed.
    """
    patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
    from scripted_game import install_virtual_host_clock
    from vnflight import act_settle, handlers, settle as settle_mod

    clock = install_virtual_host_clock(monkeypatch)
    monkeypatch.setitem(globals(), "time", clock)

    monkeypatch.setattr(handlers, "_ACT_STORY_HANDBACK_SECONDS", 4.0)
    monkeypatch.setattr(act_settle, "_ACT_STORY_HANDBACK_SECONDS", 4.0)
    monkeypatch.setattr(settle_mod, "_ACT_STORY_HANDBACK_SECONDS", 4.0)

    client = ScriptedBridgeClient()
    ctx = handlers.HandlerContext(client=client)
    receipt = _choice_handoff_scoped_choice_receipt()
    client.set_transaction(receipt)
    client._active_action_nonces.append("n1")
    client._action_nonce_started["n1"] = time.time()

    active = [True]
    emitted = []
    seq = [100]

    def emit_next():
        if not active[0]:
            return
        seq[0] += 1
        emitted.append(seq[0])
        receipt["events"] = receipt["events"] + [{
            "type": "narration",
            "text": "Line {}.".format(seq[0]),
            "_seq": seq[0],
            "action_id": 7,
        }]
        receipt["delivery_end"] = seq[0]
        clock.after(0.3, emit_next)

    emit_next()
    try:
        result = {}
        issued_at = time.monotonic()
        _choice_handoff_settle(ctx, result, _choice_handoff_act_params(issued_at))
        elapsed = time.monotonic() - issued_at

        # The whole point: it did not run to the caller's 60 s budget, and it
        # landed at the constant rather than a chunk boundary beyond it.
        assert elapsed < handlers._ACT_STORY_HANDBACK_SECONDS + 2.0, elapsed
        assert result.get("story_continues") is True
        assert act_settle.act_story_handback_hint() in result["warning"]

        # The numeric-act contract: story only, nothing numbered to answer.
        assert not result.get("pending")
        rendered = handlers.render_tool_result_text(result)
        assert "CHOICE REQUIRED" not in rendered
        # The applied choice now has an explicit receipt, not a live menu.
        assert 'Selected ' + receipt['resolved_label'] in rendered
        act_lines = _choice_handoff_story_lines(result.get("text"))
        assert act_lines, "the story so far must be returned, not withheld"

        # ... and the caller's next wait() continues the same transaction.
        # The successor menu arrives only once the burst ends, exactly as the
        # bridge settles a choice receipt.
        time.sleep(0.6)
        active[0] = False
        receipt["transaction_state"] = "settled"
        receipt["settled_pending"] = {
            "type": "choice_request",
            "id": "menu-2",
            "choices": ["Open the file", "Leave it"],
        }
        client.script_state["pending_request"] = receipt["settled_pending"]
        continuation = handlers.handle_wait(ctx, {"timeout": 10})
    finally:
        active[0] = False

    wait_lines = _choice_handoff_story_lines(continuation.get("text"))
    assert wait_lines, "the wait must continue the same story"
    # No duplicate and no gap across the hand-back seam.
    assert not set(act_lines) & set(wait_lines)
    last_act = int(act_lines[-1].split()[-1].strip("."))
    first_wait = int(wait_lines[0].split()[-1].strip("."))
    assert first_wait == last_act + 1, (act_lines[-1], wait_lines[0])
    assert continuation.get("pending"), "the successor menu was never presented"


def test_the_scoped_handback_is_measured_from_when_the_act_was_issued(
    monkeypatch,
):
    """The bound is wall time, not qualified time.

    recorded,
    because the clock only started once the receipt's own scoped drain had
    returned.  Give the act a head start and the hand-back must arrive
    EARLIER, not at the same distance from the settle loop's first look.
    """
    from scripted_game import install_virtual_host_clock
    from vnflight import act_settle, handlers, settle as settle_mod

    clock = install_virtual_host_clock(monkeypatch)
    monkeypatch.setitem(globals(), "time", clock)

    monkeypatch.setattr(handlers, "_ACT_STORY_HANDBACK_SECONDS", 4.0)
    monkeypatch.setattr(act_settle, "_ACT_STORY_HANDBACK_SECONDS", 4.0)
    monkeypatch.setattr(settle_mod, "_ACT_STORY_HANDBACK_SECONDS", 4.0)

    client = ScriptedBridgeClient()
    ctx = handlers.HandlerContext(client=client)
    receipt = _choice_handoff_scoped_choice_receipt()
    client.set_transaction(receipt)
    client._active_action_nonces.append("n1")
    client._action_nonce_started["n1"] = time.time()

    active = [True]
    seq = [200]

    def emit_next():
        if not active[0]:
            return
        seq[0] += 1
        receipt["events"] = receipt["events"] + [{
            "type": "narration",
            "text": "Line {}.".format(seq[0]),
            "_seq": seq[0],
            "action_id": 7,
        }]
        receipt["delivery_end"] = seq[0]
        clock.after(0.3, emit_next)

    emit_next()
    try:
        # The act was issued two seconds before this settle call -- pre-act
        # reads, submission, acceptance.  Those seconds are inside the bound.
        issued_at = time.monotonic() - 2.0
        result = {}
        started = time.monotonic()
        _choice_handoff_settle(ctx, result, _choice_handoff_act_params(issued_at))
        elapsed = time.monotonic() - started
    finally:
        active[0] = False

    assert result.get("story_continues") is True
    # 4 s bound, 2 s already spent: the drain may hold roughly two more.
    assert elapsed < handlers._ACT_STORY_HANDBACK_SECONDS, elapsed
    assert time.monotonic() - issued_at < (
        handlers._ACT_STORY_HANDBACK_SECONDS + 2.0
    )


def test_a_choice_whose_menu_appears_early_still_returns_on_the_decision(monkeypatch):
    """The hand-back must not delay an act that simply finished.

    The successor menu lands well inside the hand-back window; the receipt
    settles with it and the act returns on E1+E3, with the menu, and without
    the story-continues marker.
    """
    from scripted_game import install_virtual_host_clock
    from vnflight import handlers

    clock = install_virtual_host_clock(monkeypatch)
    monkeypatch.setitem(globals(), "time", clock)

    client = ScriptedBridgeClient()
    ctx = handlers.HandlerContext(client=client)
    receipt = _choice_handoff_scoped_choice_receipt()
    client.set_transaction(receipt)
    client._active_action_nonces.append("n1")
    client._action_nonce_started["n1"] = time.time()

    for idx in range(4):
        seq = 301 + idx

        def push_line(s=seq):
            receipt["events"] = receipt["events"] + [{
                "type": "narration",
                "text": "Line {}.".format(s),
                "_seq": s,
                "action_id": 7,
            }]
            receipt["delivery_end"] = s

        if idx == 0:
            push_line()
        else:
            clock.after(0.4 * idx, push_line)

    def settle_menu():
        receipt["transaction_state"] = "settled"
        receipt["settled_pending"] = {
            "type": "choice_request",
            "id": "menu-2",
            "choices": ["Open the file", "Leave it"],
        }
        client.script_state["pending_request"] = receipt["settled_pending"]

    clock.after(1.6, settle_menu)
    result = {}
    issued_at = time.monotonic()
    _choice_handoff_settle(ctx, result, _choice_handoff_act_params(issued_at))
    elapsed = time.monotonic() - issued_at

    assert elapsed < handlers._ACT_STORY_HANDBACK_SECONDS, elapsed
    assert not result.get("story_continues")
    assert result.get("pending"), "the successor menu must be presented"
    assert "menu-2" == handlers._pending_request_id(result)


# ---------------------------------------------------------------------------
# Acting straight off a hand-back
# ---------------------------------------------------------------------------
#
# The hand-back returns while the prior receipt is still applied and its burst
# is still running.  Two agents each answered the successor menu
# the moment it rendered and were told "Another action is still in flight" ten
# seconds later.  The bridge now admits over an applied blocker whose outcome
# grace has run (tests/test_bridge.py), and reports the hold when it has not;
# from the caller's side the act must simply land, and the burst that was still
# arriving must cross the seam exactly once.

_RENDER_BINDING_SUCCESSOR_MENU = {
    "type": "choice_request",
    "id": "menu-2",
    "choices": ["What is coming? Tell me everything.", "Who sent you?"],
}


def test_act_during_unread_burst_returns_story_before_accepting_new_choice(
    monkeypatch,
):
    patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
    from scripted_game import install_virtual_host_clock
    from vnflight import act_settle, handlers, settle as settle_mod

    clock = install_virtual_host_clock(monkeypatch)
    monkeypatch.setitem(globals(), "time", clock)

    monkeypatch.setattr(handlers, "_ACT_STORY_HANDBACK_SECONDS", 3.0)
    monkeypatch.setattr(act_settle, "_ACT_STORY_HANDBACK_SECONDS", 3.0)
    monkeypatch.setattr(settle_mod, "_ACT_STORY_HANDBACK_SECONDS", 3.0)

    client = ScriptedBridgeClient()
    ctx = handlers.HandlerContext(client=client)
    prior = {
        "action_nonce": "n1",
        "action_id": 7,
        "transaction_state": "applied",
        "pending": True,
        "resolved_as": "choice",
        "delivery_end": 100,
        "events": [],
    }
    client.set_transaction(prior, nonce="n1")
    client._active_action_nonces.append("n1")
    client._action_nonce_started["n1"] = time.time()

    # The bridge's own reattribution, scripted: rows belong to the prior act
    # until the successor is DISPATCHED, and to the successor after that.
    owner = {"receipt": prior, "action_id": 7}
    active = [True]
    seq = [100]

    def emit_next():
        if not active[0]:
            return
        seq[0] += 1
        receipt = owner["receipt"]
        row = {
            "type": "narration",
            "text": "Line {}.".format(seq[0]),
            "_seq": seq[0],
            "action_id": owner["action_id"],
        }
        receipt["events"] = receipt["events"] + [dict(row)]
        receipt["delivery_end"] = seq[0]
        # push_event puts every row on BOTH lanes: the owning receipt's
        # scoped drain and the ordinary transcript.  Delivering each row
        # exactly once across the two is the client ledger's job.
        client.push_events(dict(row))
        clock.after(0.3, emit_next)

    def answer_post(path, payload):
        if path != "/command" or payload.get("name") != "act":
            return None
        nonce = payload.get("nonce")
        if len(
            [1 for call_path, body in client.http_posts
             if call_path == "/command" and body.get("name") == "act"]
        ) == 1:
            # The bridge that has not yet let go: one 409, and it says when
            # the gate reopens rather than leaving the client to guess.
            return 409, {
                "action_nonce": nonce,
                "transaction_state": "rejected",
                "pending": False,
                "reason": "action_in_flight",
                "blocking_action_id": 7,
                "blocking_action_nonce": "n1",
                "blocking_transaction_state": "applied",
                "admission_retry_after": 0.4,
            }
        successor = {
            "action_nonce": nonce,
            "action_id": 8,
            "transaction_state": "settled",
            "pending": False,
            "resolved_as": "choice",
            "delivery_end": owner["receipt"]["delivery_end"],
            "events": [],
            "settled_pending": {
                "type": "choice_request",
                "id": "menu-3",
                "choices": ["Ask about the probe", "Say nothing"],
            },
        }
        client.set_transaction(successor, nonce=str(nonce))
        owner["receipt"] = successor
        owner["action_id"] = 8
        return 200, {
            "action_nonce": nonce,
            "action_id": 8,
            "transaction_state": "accepted",
            "pending": True,
        }

    client.post_handler = answer_post
    emit_next()
    try:
        handback = handlers.handle_wait(ctx, {"timeout": 20})
        # The successor menu is on screen by the time the agent answers it.
        client.script_state["pending_request"] = dict(_RENDER_BINDING_SUCCESSOR_MENU)
        started = time.monotonic()
        act_result = handlers.handle_act(ctx, {
            "target": "1",
            "timeout": 15,
            "_result_deadline": started + 15,
        })
        act_elapsed = time.monotonic() - started
        active[0] = False
        tail = handlers.handle_wait(ctx, {"timeout": 3})
    finally:
        active[0] = False

    assert handback.get("story_continues") is True
    assert act_settle.act_story_handback_hint() in handback["warning"]

    # A visible successor cannot overtake unread predecessor narration.
    # Return the burst without submitting the new choice.
    assert act_result.get("_act_not_submitted") is True
    assert "previous action" in act_result["error"]
    assert act_elapsed < 8.0, act_elapsed

    act_posts = [
        body for path, body in client.http_posts
        if path == "/command" and body.get("name") == "act"
    ]
    assert act_posts == []

    # ... and the burst that was mid-flight crossed the seam intact.
    #
    # Dup-not-drop, stated exactly: every row the bridge emitted reaches the
    # agent exactly once across the three calls.  It is deliberately NOT
    # "the act continues the hand-back line for line": rows attributed to the
    # retired nonce after the client stopped draining it come back on the
    # ORDINARY lane, so the act's own drain sees the successor's rows and the
    # following wait() picks up the tail.  Both orders are the real system;
    # a row served twice, or never, would not be.
    handback_lines = _choice_handoff_story_lines(handback.get("text"))
    act_lines = _choice_handoff_story_lines(act_result.get("text"))
    tail_lines = _choice_handoff_story_lines(tail.get("text"))
    assert handback_lines, "the hand-back must return the story so far"
    assert act_lines, "the act must return the burst it drained"
    delivered = handback_lines + act_lines + tail_lines
    assert len(delivered) == len(set(delivered)), delivered
    seqs = sorted(int(line.split()[-1].strip(".")) for line in delivered)
    assert seqs == list(range(seqs[0], seqs[0] + len(seqs))), seqs
    assert seqs[0] == 101


# ---------------------------------------------------------------------------
# Every story-only act return carries the marker
# ---------------------------------------------------------------------------


def test_a_numeric_act_recovered_mid_scene_carries_the_handback_hint(monkeypatch):
    """The ~13.2 s exit path: a numeric act that never dispatched a click.

    ``_bind_numeric_act_target`` refuses a number when nothing is numbered --
    unless ``_recover_numeric_act_during_autoadvance`` can drain the story
    that raced the click, in which case it returns a SUCCESSFUL result from
    inside the phase loop, before ``handle_act`` ever reaches the finalize
    pass.  Recorded runs had 7 of those: continuing story, no menu, no marker,
    all at ~13.2 s (a 1.5 s state-change probe plus the recovery drain's cap).
    """
    from scripted_game import install_virtual_host_clock
    from vnflight import act_settle, handlers

    clock = install_virtual_host_clock(monkeypatch)
    monkeypatch.setitem(globals(), "time", clock)

    client = ScriptedBridgeClient()
    ctx = handlers.HandlerContext(client=client)
    # The agent answered "6: Step away from the console" a turn ago, so the
    # menu this "4" replies to is already consumed and nothing is numbered.
    client.last_request_id = "menu-1"
    client.presented_decision = dict(request_id="menu-1", choices=None, snapshot=None)

    clock.after(
        0.5,
        lambda: client.push_events(
            {"type": "narration", "text": "Line 501.", "_seq": 501},
            {"type": "dialogue", "text": "Line 502.", "_seq": 502},
        ),
    )
    issued = time.monotonic()
    result = handlers.handle_act(ctx, {
        "target": "4",
        "timeout": 8,
        "_result_deadline": issued + 8,
    })

    # Nothing was ever clicked -- no act reached the bridge.
    assert not [
        body for path, body in client.http_posts
        if path == "/command" and body.get("name") == "act"
    ]
    assert result.get("_recovered_after_advance") is True
    assert _choice_handoff_story_lines(result.get("text")), "the drained story is returned"
    assert not result.get("pending")

    # Recovery can show the new story, but must not credit an unexecuted act.
    assert result["success"] is False
    rendered = handlers.render_tool_result_text(result)
    assert result["error"] in rendered
    assert "Line 501." in rendered


def test_the_finalize_pass_marks_any_story_only_act_return(monkeypatch):
    """One place, one rule: story, nothing to answer, no ending -> the hint."""
    patch_text_interface(monkeypatch, ['mcp'])  # MCP wording
    from vnflight import act_settle, handlers

    result = {
        "ok": True, "success": True,
        "transaction_state": "settled",
        "text": "The reroute queue answers.",
    }
    handlers.finalize_act_presentation(result, actionable_decision=False)

    assert result["story_continues"] is True
    assert act_settle.act_story_handback_hint() in result["warning"]


@pytest.mark.parametrize("shape", [
    {"pending": "--- CHOICE REQUIRED ---\n  1: Stay"},
    {"buttons": "--- OTHER ---\n  1: CLOSE"},
    {"_data": {"pending": {"type": "choice_request", "id": "m"}}},
    {"stream_closed": True},
    {"result_timeout_reached": True},
    {"_scene_unchanged": True},
    {"error": "Did not act - nothing is numbered right now."},
    {"ok": False, "success": False, "transaction_state": "failed"},
])
def test_the_finalize_pass_stays_silent_where_wording_already_exists(shape):
    """Anything to answer, an ending, or its own wording: no second promise."""
    from vnflight import handlers

    result = {
        "ok": True, "success": True,
        "transaction_state": "settled",
        "text": "The reroute queue answers.",
    }
    result.update(shape)
    handlers.finalize_act_presentation(result, actionable_decision=False)

    assert "story_continues" not in result


def test_a_silent_game_still_stops_at_the_story_drains_idle_cap(monkeypatch, simulated_host_time):
    """The drains' own caps stay the fallback for games that say nothing.

    The hand-back clock only runs while story is arriving, so a genuinely
    silent game reaches no hand-back at all and must still be bounded by the
    story-gap drain's idle window rather than the caller's whole budget.
    """
    from vnflight import handlers
    monkeypatch.setitem(globals(), "time", simulated_host_time)

    client = ScriptedBridgeClient()
    ctx, settle = _settle_observer(client)
    settle.note_transaction({"transaction_state": "applied"})
    opening = {"text": "The corridor is empty."}
    assert settle.story_handback_at is None

    params = {
        "timeout": 60,
        "_result_deadline": time.monotonic() + 60,
        "_story_transition_idle_timeout": 1.5,
    }
    started = time.monotonic()
    handlers._drain_story_gap_after_choice_action(
        ctx, {}, params, opening, settle)
    elapsed = time.monotonic() - started

    assert 1.0 < elapsed < 6.0, elapsed


class _SuccessorMenuClient(MockClient):
    """A choice whose successor menu renders only after several polls."""

    def __init__(self, story_waits=3):
        super().__init__()
        self._act_result = {
            "ok": True,
            "success": True,
            "resolved_as": "choice",
            "label": "Open the hatch",
        }
        self._story_waits = story_waits
        self.wait_calls = 0

    def wait(self, timeout=60, **kw):
        self.calls.append(("wait", {"timeout": timeout, **kw}))
        self.wait_calls += 1
        if self.wait_calls == 1:
            return MockWaitResult(
                events=[{"type": "narration", "text": "The hatch groans."}],
                transaction={
                    "action_nonce": "n1",
                    "action_id": 4,
                    "transaction_state": "settled",
                    "pending": False,
                },
            )
        if self.wait_calls <= self._story_waits:
            # The successor has NOT rendered yet.
            return MockWaitResult()
        return MockWaitResult(pending={
            "type": "choice_request",
            "id": "menu-2",
            "choices": ["Climb down", "Stay"],
        })


def test_choice_act_returns_when_the_successor_menu_renders():
    """(c) The decision ends the act -- and nothing earlier does."""
    from vnflight import handlers
    from vnflight.handlers import HandlerContext

    client = _SuccessorMenuClient()
    ctx = HandlerContext(client=client)
    result = dict(client._act_result)
    result["action_nonce"] = "n1"

    handlers._settle_wait_after_action(
        ctx,
        result,
        {"timeout": 20, "action_nonce": "n1",
         "_story_transition_idle_timeout": 20},
        button_context=False,
        pre_state_sig=None,
        pre_rendered=None,
        pre_visible_sig=None,
        pre_pending_id="menu-1",
        pre_was_button_only=False,
        acted_request_id="menu-1",
    )

    assert "Climb down" in result["pending"]
    assert "The hatch groans." in result["text"]
    # It kept polling across the un-rendered successor rather than handing
    # back the empty frames, and stopped as soon as the menu appeared.
    assert client.wait_calls >= 4


def test_screen_action_cleanup_keeps_the_actions_own_script_lines(monkeypatch, simulated_host_time):
    """Screen path: a say line is not "rendered state".

    Sequence test on a real ``BridgeClient``.  The action's own NVL line is
    parked by the production ``ordinary_action_id`` fence, the screen action
    then settles through ``state()`` and retires its receipt, and the line
    must reach the agent -- on the act result if the cleanup receipt still
    holds it, otherwise on the next wait -- and exactly once.
    """
    from vnflight import handlers
    monkeypatch.setitem(globals(), "time", simulated_host_time)

    client = ScriptedBridgeClient(state={"status": "running"})
    client.set_screen({
        "buttons": [{"label": "CLOSE", "screen": "evidence_screen"}],
    })
    client.push_events({
        "type": "narration", "text": "The lab hums to itself.", "_seq": 100,
    })
    assert [event["_seq"] for event in client.poll(timeout=0)] == [100]

    repair_line = (
        "Dr. Voss, the storm has damaged the antenna array. A local bypass "
        "requires one spare coupling."
    )
    client.push_events({
        "type": "dialogue", "character": "ARIA>", "text": repair_line,
        "mode": "nvl", "action_id": 27, "_seq": 130,
    })
    # An ordinary poll owned by another action fences this row into the
    # prefetch stash instead of delivering it -- production's own path.
    assert client.poll(timeout=0, ordinary_action_id=11) == []
    assert [e["_seq"] for e in client._prefetched_events] == [130]

    client.set_transaction({
        "action_nonce": "n27", "action_id": 27,
        "transaction_state": "settled", "pending": False,
    })
    ctx = handlers.HandlerContext(client=client)
    result = {
        "ok": True, "success": True, "resolved_as": "button",
        "action_nonce": "n27", "action_id": 27,
    }
    handlers._settle_state_after_screen_action(
        ctx,
        result,
        {"_result_deadline": time.monotonic() + 3},
        pre_state_sig=None,
        pre_was_button_only=False,
    )
    act_text = handlers.render_tool_result_text(result)

    follow_up = handlers.render_tool_result_text(
        handlers.handle_wait(ctx, {"timeout": 1}))

    delivered = "\n".join([act_text, follow_up])
    assert repair_line in delivered, (
        "the screen-action cleanup dropped the script line the panel state "
        "cannot represent"
    )
    assert delivered.count(repair_line) == 1
    assert client._prefetched_events == []


def test_act_settle_keeps_story_a_rejected_followup_wait_consumed(monkeypatch):
    """Wait path: a consumed wait is never droppable.

    Sequence test on a real ``BridgeClient``.  The post-settle follow-up wait
    inside ``_settle_wait_after_action`` polls the ordinary lane, so it moves
    the cursor and books action rows in the delivery ledger.  Rejecting its
    render because no successor menu rendered yet -- the NVL interlude
    between a console screen and its next menu -- must not take the script
    lines it drained with it.
    """
    from scripted_game import install_virtual_host_clock
    from vnflight import handlers

    clock = install_virtual_host_clock(monkeypatch)
    monkeypatch.setitem(globals(), "time", clock)

    console_pending = {
        "type": "choice_request", "id": "console-1",
        "choices": ["01 ARIA TRUST PROTOCOL", "Step away from the console."],
    }
    client = ScriptedBridgeClient(state={
        "status": "waiting_for_input",
        "context": {"context": "game"},
        "pending_request": dict(console_pending),
    })
    client.set_screen({"buttons": [
        {"label": "01 ARIA TRUST PROTOCOL"},
        {"label": "Step away from the console."},
    ]})
    client.push_events({
        "type": "narration", "text": "The console waits.", "_seq": 100,
    })
    assert [event["_seq"] for event in client.poll(timeout=0)] == [100]

    opening = "Every speaker on the station clears its throat at once."
    client.set_transaction({
        "action_nonce": "n27", "action_id": 27,
        "transaction_state": "settled", "pending": False,
        "admission_open": True, "delivery_end": 120,
        "settled_pending": dict(console_pending),
        "events": [{
            "type": "narration", "text": opening, "mode": "nvl",
            "action_id": 27, "_seq": 120,
        }],
    })
    client.push_events({
        "type": "narration", "text": opening, "mode": "nvl",
        "action_id": 27, "_seq": 120,
    })

    alert = "ALERT: ANTENNA ARRAY DAMAGE DETECTED"
    repair = "A local bypass requires one spare coupling."

    ctx = handlers.HandlerContext(client=client)
    pre_rendered = handlers.handle_state(
        ctx, {"brief": False, "_suppress_details": True})

    clock.after(
        1.8,
        lambda: client.set_screen({"buttons": [
            {"label": "01 ARIA TRUST PROTOCOL"},
            {"label": "Step away from the console. (used)"},
        ]}),
    )

    def close_into_nvl():
        client.script_state["pending_request"] = None
        client.script_state["status"] = "running"
        client.set_screen({"buttons": []})
        client.push_events(
            {"type": "dialogue", "character": "SYSTEM", "text": alert,
             "mode": "nvl", "_seq": 132},
            {"type": "dialogue", "character": "ARIA>", "text": repair,
             "mode": "nvl", "_seq": 138},
        )

    clock.after(3.0, close_into_nvl)
    result = {
        "ok": True, "success": True, "resolved_as": "button",
        "interaction_type": "choice", "wait_after_action": True,
        "label": "Step away from the console.",
        "action_nonce": "n27", "action_id": 27,
    }
    handlers._settle_wait_after_action(
        ctx,
        result,
        {"timeout": 4, "action_nonce": "n27",
         "_result_deadline": time.monotonic() + 16},
        button_context=True,
        pre_state_sig=handlers._state_signature(pre_rendered),
        pre_rendered=pre_rendered,
        pre_visible_sig=handlers._visible_output_signature(pre_rendered),
        pre_pending_id=None,
        pre_was_button_only=True,
        acted_request_id=None,
        pre_act_seq=100,
    )
    act_text = handlers.render_tool_result_text(result)
    follow_up = handlers.render_tool_result_text(
        handlers.handle_wait(ctx, {"timeout": 2}))

    delivered = "\n".join([act_text, follow_up])
    assert opening in delivered
    for line in (alert, repair):
        assert line in delivered, (
            "a follow-up wait consumed {!r} and the settle chain threw its "
            "render away".format(line)
        )
        assert delivered.count(line) == 1


def test_absorbed_story_never_repeats_what_the_result_already_shows():
    """The carry is dup-tolerant, but it is not a duplicator."""
    from vnflight import handlers

    result = {"text": "Line one.\nLine two."}
    handlers._merge_newer_render(result, {
        "text": "Line two.\nLine three.",
        "_data": {"story": [
            {"type": "narration", "text": "Line two."},
            {"type": "narration", "text": "Line three."},
        ]},
    }, keep_story=True, adopt_state=False)
    assert result["text"].splitlines() == [
        "Line one.", "Line two.", "Line three.",
    ]

    # A screen scrape is current state, not an occurrence: still droppable.
    screen_only = {"text": "Line one."}
    handlers._merge_newer_render(screen_only, {
        "text": "FIELD KIT",
        "_data": {"story": [
            {"type": "screen_text", "text": "FIELD KIT",
             "source": "screen_text"},
        ]},
    }, keep_story=True, adopt_state=False)
    assert screen_only["text"] == "Line one."


def test_acceptance_unknown_receipt_keeps_its_recovery_guidance():
    """(f) Not-settled receipts are untouched by the settle policy."""
    from vnflight.handlers import HandlerContext, handle_act

    class UnknownAcceptanceClient(MockClient):
        def act_transaction(self, target, *, action_nonce=None,
                            accept_timeout=15.0, deadline=None,
                            invocation=None, expected_snapshot=None, expected_interaction=None, expected_decision=None, expected_epoch=None):
            self.calls.append(("act_transaction", target))
            return {
                "action_nonce": "unknown-1",
                "reset_generation": 0,
                "submitted_target": target,
                "transaction_state": "acceptance_unknown",
                "pending": True,
            }

        def action_transaction(self, action_nonce, *, timeout=3.0):
            return {
                "action_nonce": "unknown-1",
                "transaction_state": "acceptance_unknown",
                "pending": True,
            }

    client = UnknownAcceptanceClient()
    client._state = {"pending_request": {
        "type": "choice_request", "id": "menu-1", "choices": ["Go north"],
    }}
    ctx = HandlerContext(client=client)

    result = handle_act(ctx, {"target": "1", "wait": True, "timeout": 3})

    assert result["transaction_state"] == "acceptance_unknown"
    assert "execution is not confirmed" in result.get("warning", "")
    assert result["outcome_confirmed"] is False
    assert "story_continues" not in result
    assert result["transaction"]["action_nonce"] == "unknown-1"


def test_story_gap_drain_extends_idle_window_on_new_story(ctx, monkeypatch):
    from vnflight import handlers

    now = 0.0
    wait_results = [
        {
            "text": "[Narrator] The duel continues.",
            "story": [{"type": "dialogue", "character": "Narrator", "text": "The duel continues."}],
        },
        {
            "text": "[Narrator] The opening appears.",
            "story": [{"type": "dialogue", "character": "Narrator", "text": "The opening appears."}],
        },
        {
            "pending": "--- CHOICE REQUIRED ---\n  1: Magic sword",
            "_data": {
                "pending": {
                    "type": "choice",
                    "choices": [{"label": "Magic sword", "index": 1}],
                },
            },
        },
    ]
    calls = []

    def fake_time():
        return now

    def fake_handle_wait(wait_ctx, params):
        nonlocal now
        calls.append(params)
        now += 10.0
        return wait_results.pop(0)

    from vnflight import wait_handlers as _wait_handlers
    monkeypatch.setattr(handlers.time, "monotonic", fake_time)
    monkeypatch.setattr(_wait_handlers, "handle_wait", fake_handle_wait)

    result = {
        "text": "[Narrator] You trade attacks.",
        "story": [{"type": "dialogue", "character": "Narrator", "text": "You trade attacks."}],
    }
    initial_wait = dict(result)

    final = handlers._drain_story_gap_after_choice_action(
        ctx,
        result,
        {"timeout": 50},
        initial_wait,
    )

    assert len(calls) == 3
    assert "duel continues" in result["text"]
    assert "opening appears" in result["text"]
    assert "Magic sword" in result["pending"]
    assert final["pending"].startswith("--- CHOICE REQUIRED ---")


def test_story_gap_drain_promotes_structured_json_story_chunks(ctx, monkeypatch):
    """A settled nonce wait must not consume JSON story without returning it."""
    from vnflight import handlers

    wait_results = [
        {
            "story": [{"type": "narration", "text": "The cursor blinks."}],
            "_data": {"story": [
                {"type": "narration", "text": "The cursor blinks."},
            ]},
        },
        {
            "story": [{"type": "narration", "text": "Another night."}],
            "_data": {"story": [
                {"type": "narration", "text": "Another night."},
            ]},
        },
        {
            "pending": {
                "type": "choice",
                "choices": [{"label": "Continue", "index": 1}],
            },
            "_data": {"pending": {
                "type": "choice",
                "choices": [{"label": "Continue", "index": 1}],
            }},
        },
    ]

    from vnflight import wait_handlers as _wait_handlers
    monkeypatch.setattr(
        _wait_handlers, "handle_wait", lambda *_args, **_kwargs: wait_results.pop(0))

    transaction = {
        "action_nonce": "start-json",
        "action_id": 1,
        "transaction_state": "settled",
    }
    result = {"transaction": transaction, "_data": {"transaction": transaction}}
    initial_wait = dict(result)

    final = handlers._drain_story_gap_after_choice_action(
        ctx,
        result,
        {
            "timeout": 5,
            "_allow_empty_story_tail": True,
            "format": "json",
        },
        initial_wait,
    )

    assert [item["text"] for item in result["story"]] == [
        "The cursor blinks.",
        "Another night.",
    ]
    assert result["transaction"] == transaction
    assert final["pending"]["choices"][0]["label"] == "Continue"
    assert wait_results == []


def test_act_without_timeout_drains_story_until_the_shared_cap(monkeypatch):
    from vnflight import handlers

    monkeypatch.setattr(handlers.time, "monotonic", lambda: 100.0)
    assert handlers._story_transition_drain_deadline({}) == pytest.approx(340.0)
    assert handlers._story_transition_drain_deadline({"timeout": None}) == pytest.approx(340.0)
    # Still inside the act's own call budget.
    assert handlers._story_transition_drain_deadline({"_result_deadline": 125.0}) == pytest.approx(125.0)


def test_story_transition_drain_deadlines_are_tunable(monkeypatch):
    from vnflight import handlers

    monkeypatch.setattr(handlers.time, "monotonic", lambda: 100.0)

    default_hard = handlers._story_transition_drain_deadline({"timeout": 120})
    assert default_hard == pytest.approx(220.0)

    default_idle = handlers._story_transition_idle_deadline({}, default_hard)
    assert default_idle == pytest.approx(120.0)

    hard = handlers._story_transition_drain_deadline(
        {"timeout": 120, "_story_transition_hard_timeout": 20}
    )
    assert hard == pytest.approx(120.0)

    idle = handlers._story_transition_idle_deadline(
        {"_story_transition_idle_timeout": 5},
        hard,
    )
    assert idle == pytest.approx(105.0)

    disabled_idle = handlers._story_transition_idle_deadline(
        {"_story_transition_idle_timeout": 0},
        hard,
    )
    assert disabled_idle == hard


def test_handle_transcript_formats_non_story_events(ctx):
    from vnflight.handlers import handle_transcript

    ctx.client._transcript = [
        {"type": "command_result", "command": "set", "success": True},
        {"type": "left_to_title"},
    ]

    result = handle_transcript(ctx, {"last": 2})

    assert result["text"] == "[Returned to the title.]"


def test_the_rewind_landing_cursor_pages_the_story_before_it(ctx):
    from vnflight.handlers import _transcript_event_cursor, handle_transcript

    events = [
        {"type": "narration", "text": "The hall is quiet."},
        {"type": "game_resumed", "reason": "rollback", "landed_after": {"who": None, "what": "Old."}},
        {"type": "narration", "text": "Later."},
        {"type": "game_resumed", "reason": "rollback", "landed_after": {"who": None, "what": "Come."}},
    ]
    # As the bridge serves it: last=0 is the whole retained transcript.
    ctx.client.transcript = lambda last=20: list(events) if last == 0 else list(events[-last:])
    # A rewind's cursor is its own rolled-back notice (here the later one):
    # the page before it ends with "Later."
    cursor = _transcript_event_cursor(events[3])
    result = handle_transcript(ctx, {"before": cursor, "last": 1})
    assert result["text"].strip() == "Later."


def test_handle_transcript_formats_choice_request_details(ctx):
    from vnflight.handlers import handle_transcript

    ctx.client._transcript = [
        {
            "type": "choice_request",
            "choices": ["Stay here", "Leave"],
            "interactions": [
                {
                    "type": "topic",
                    "display_label": "Ask about the town",
                    "category": "topics",
                },
            ],
        },
    ]

    result = handle_transcript(ctx, {"last": 1})

    assert "--- CHOICE REQUIRED ---" in result["text"]
    assert "1: Stay here" in result["text"]
    assert "2: Leave" in result["text"]
    assert "--- TOPICS ---" in result["text"]
    assert "3: Ask about the town" in result["text"]


def test_transcript_uses_post_render_disabled_choice_visibility(ctx):
    """Transient augmenter rows must not become phantom transcript choices."""
    from vnflight.handlers import handle_transcript

    ctx.client._transcript = [
        {
            "type": "choice_request",
            "choices": ["Stay close", "Keep distance"],
            "full_items": [
                {"label": "No potion", "is_disabled": True},
                {"label": "Out of quarrels", "is_disabled": True},
                {"label": "Stay close", "is_disabled": False},
                {"label": "Keep distance", "is_disabled": False},
            ],
        },
        {
            "type": "game_state",
            "choices": ["Stay close", "Keep distance"],
            "full_items": [
                {"label": "No potion", "is_disabled": True},
                {"label": "Stay close", "is_disabled": False},
                {"label": "Keep distance", "is_disabled": False},
            ],
        },
    ]

    result = handle_transcript(ctx, {"last": 2})

    assert "No potion" in result["text"]
    assert "Out of quarrels" not in result["text"]


class TestActWaitFollowup:
    """act(wait=...) controls the VN-event-wait follow-up (waiting for the
    game's next surface) -- a separate concern from the stream drain-gate.

    wait:False must NOT follow up with wait()/state(); the default
    (ctx.act_wait=True) does. This is the contract behind "does act wait
    for VN events even with wait:false?" -- it does not."""

    _PENDING = {"pending_request": {"type": "choice_request",
                                    "choices": ["Go north"]}}
    _ACT_OK = {"ok": True, "success": True, "resolved_as": "choice"}

    def test_wait_false_skips_vn_event_followup(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._state = dict(self._PENDING)
        ctx.client._act_result = dict(self._ACT_OK)
        handle_act(ctx, {"target": "1", "wait": False})
        called = [name for name, _ in ctx.client.action_calls]
        assert "act" in called
        assert "wait" not in called, f"wait:False still waited for VN events: {called}"

    def test_wait_true_does_vn_event_followup(self, ctx):
        from vnflight.handlers import handle_act
        ctx.client._state = dict(self._PENDING)
        ctx.client._act_result = dict(self._ACT_OK)
        handle_act(ctx, {"target": "1", "wait": True})
        called = [name for name, _ in ctx.client.action_calls]
        assert "wait" in called, f"wait:True should follow up with wait(): {called}"

    def test_default_act_wait_follows_up(self, ctx):
        # No explicit wait -> ctx.act_wait default (True) -> it waits.
        from vnflight.handlers import handle_act
        ctx.client._state = dict(self._PENDING)
        ctx.client._act_result = dict(self._ACT_OK)
        assert ctx.act_wait is True
        handle_act(ctx, {"target": "1"})
        called = [name for name, _ in ctx.client.action_calls]
        assert "wait" in called, f"default act should follow up with wait(): {called}"

    @pytest.mark.parametrize("falsy", [False, "false", "False", "0", "no", "off"])
    def test_falsy_wait_values_skip_followup(self, falsy):
        # wait may arrive as a string from the MCP layer; falsy spellings must
        # not silently flip back into waiting (the act(wait:false) bug).
        from vnflight.handlers import HandlerContext, handle_act
        c = MockClient(); c._state = dict(self._PENDING); c._act_result = dict(self._ACT_OK)
        ctx = HandlerContext(client=c)
        handle_act(ctx, {"target": "1", "wait": falsy})
        called = [name for name, _ in c.action_calls]
        assert "wait" not in called, f"wait={falsy!r} wrongly waited: {called}"

    @pytest.mark.parametrize("truthy", [True, "true", "yes", "1"])
    def test_truthy_wait_values_follow_up(self, truthy):
        from vnflight.handlers import HandlerContext, handle_act
        c = MockClient(); c._state = dict(self._PENDING); c._act_result = dict(self._ACT_OK)
        ctx = HandlerContext(client=c)
        handle_act(ctx, {"target": "1", "wait": truthy})
        called = [name for name, _ in c.action_calls]
        assert "wait" in called, f"wait={truthy!r} should follow up: {called}"
