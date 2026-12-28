"""An advancing passage can outlive a call and its menu shortcuts."""
import pytest

from test_native_choice_screen_successor import native_menu
from test_settlement_truth import fake_clock
from format_helpers import patch_text_interface
from vnflight import format as vnformat, handlers
from vnflight.client import BridgeClient


def play(monkeypatch, shortcuts=2, *, start=False, timeout=None):
    patch_text_interface(monkeypatch, ["mcp"])
    now = fake_clock(monkeypatch)
    if start:
        from test_target_activation_settlement import scenario
        p = scenario()
        label = "[image button, middle right, x730 y110]"
        rows = [dict(id="menu:1", display_label=label, screen="menu", type="nav", category="other",
                     source="button", action_names=["Start"], action_strs=["Start"], index=1)]
        buttons = [dict(label=label, screen="menu", actions=["Start"], category="other", id="menu:1", index=1)]
        p.event("context", context="main_menu")
        p.event("screen_content", interactions=rows, buttons=buttons, screens=["menu"],
                main_menu=True, title_showing=True)
        p.event("game_state", interactions=rows, screen_buttons=buttons, main_menu=True, title_showing=True)
    else:
        p = native_menu(admit=False)
    client = BridgeClient("http://127.0.0.1:1")
    ctx = handlers.HandlerContext(client)
    nonce = []
    opening = now[0] + 22.6
    next_line = [opening - 20 if start else now[0] + 4]

    def get(path, params=None, **kwargs):
        if nonce and now[0] >= next_line[0]:
            if start and next_line[0] < opening:
                p.event("pause", delay=2.)
            else:
                p.event("dialogue", text="Tide %s." % next_line[0])
                if start:
                    p.event("game_state", interactions=[], screen_buttons=[], playback_status=dict(
                        auto_advance_requested=True, native_afm_enabled=True, mode="afm",
                        line_awaits_click=True, pause_reason=None))
                    next_line[0] = float("inf")
                else:
                    panel()
            next_line[0] += 4
        params = params or {}
        if path == "/transaction":
            if "ack" in params:
                p.game.acknowledge_action_events(nonce[0], params["ack"])
            return 200, {"transaction": p.game.get_action_transaction(nonce[0])}
        state = p.game.get_state(int(params.get("since", 0)))
        return 200, {"/state": state, "/status": {"status": "running"},
                     "/screen": {"screen": state["screen"]},
                     "/pending": {"pending": state["pending_request"]},
                     "/game-state": {"game_state": state["game_state"]}}[path]

    def post(path, command, **kwargs):
        nonce.append(command["nonce"])
        ok, error, receipt = p.game.submit_command_with_ack(command)
        assert ok, error
        assert p.game.consume_command()["nonce"] == nonce[0]
        if start:
            p.event("command_result", command="act", nonce=nonce[0], success=True,
                    execution_pending=True, resolved_as="button", interaction_type="nav", label=label)
            p.event("command_result", command="act", nonce=nonce[0], success=True,
                    execution_pending=False, click_executed=True)
            p.event("context", context="in_game")
            p.event("screen_content", interactions=[], buttons=[], screens=[], main_menu=False, title_showing=False)
            p.event("game_state", interactions=[], screen_buttons=[], playback_status=dict(
                auto_advance_requested=True, native_afm_enabled=True, mode="afm", line_awaits_click=False))
            return 200, dict(receipt, ok=True, success=True)
        p.event("command_result", command="act", nonce=nonce[0], success=True,
                execution_pending=True, resolved_as="choice")
        p.event("command_result", command="act", nonce=nonce[0], success=True,
                execution_pending=False, execution_applied=True, click_executed=True, retry_safe=False)
        p.event("choice_resolved", request_id="menu", label="Leave")
        p.event("narration", text="The tide rises.")
        panel()
        return 200, dict(receipt, ok=True, success=True)

    def panel():
        rows = [dict(id="bar:" + label, display_label=label, screen="bar",
                     source="button", type="nav", action_names=["ShowMenu"],
                     action_strs=["ShowMenu screen=" + label], index=i)
                for i, label in enumerate(["Journal", "Options"][:shortcuts], 1)]
        if timeout:
            rows = focus_rows()
        buttons = [dict(label=r["display_label"], screen=r["screen"], actions=r["action_names"],
                        id=r["id"], index=r["index"]) for r in rows]
        p.event("screen_content", interactions=rows, buttons=buttons, screens=["bar"])
        p.event("game_state", interactions=rows, screen_buttons=buttons,
                playback_status=dict(auto_advance_requested=True, native_afm_enabled=True,
                                     mode="afm", line_awaits_click=True, pause_reason=None))

    client._get = get
    client._post = post
    assert (label if start else "Leave") in str(handlers.handle_tool(ctx, "state", {"brief": False}))
    options = {"result_timeout": 240} if timeout is None else {"timeout": timeout}
    result = handlers.handle_tool(ctx, "act", {"target": "1", **options})
    return now, p, ctx, result


@pytest.mark.parametrize("shortcuts", [1, 2])
def test_navigation_is_not_a_successor_at_the_act_deadline(monkeypatch, shortcuts):
    _, _, _, result = play(monkeypatch, shortcuts)
    text = handlers.render_tool_result_text(result)
    assert "The tide rises." in text and "Journal" in text, text
    assert "successor menu" not in text and not result["transaction"].get("successor_actionable"), text
    assert text.count("wait(") == 1 and text.index("wait(") > text.index("The tide rises."), text


def test_progress_across_three_long_reads_is_not_lost_recovery(monkeypatch):
    now, p, ctx, result = play(monkeypatch)
    # Two more capped waits take us past ten minutes on this one action.
    for i in range(3):
        result = handlers.handle_tool(ctx, "wait", {"timeout": 6} if i == 2 else {})
        text = handlers.render_tool_result_text(result)
        assert "Tide " in text and "unconfirmed" not in text and "recovery stopped" not in text, text
        assert result["transaction_state"] == "applied", text
    assert now[0] > 1700
    p.game.set_pending_request(dict(type="choice_request", id="next", choices=["Swim", "Stay"]))
    result = handlers.handle_tool(ctx, "wait", {"timeout": 5})
    assert "Swim" in handlers.render_tool_result_text(result)
    assert not ctx.client._active_action_nonces


def test_a_visible_successor_keeps_one_scoped_instruction_after_the_menu(monkeypatch):
    patch_text_interface(monkeypatch, ["mcp"])
    result = dict(text="A fork.", pending="--- CHOICE REQUIRED ---\n  1: Stay",
                  transaction=dict(transaction_state="applied", action_nonce="pick"))
    handlers._mark_act_result_timeout(result, actionable_decision=True)
    handlers.finalize_act_presentation(result, actionable_decision=True)
    text = handlers.render_tool_result_text(result)
    assert text.count("wait(") == 1 and 'wait(action_nonce="pick")' in text, text
    assert text.index("A fork.") < text.index("1: Stay") < text.index("Note:"), text
    assert result["transaction"]["successor_actionable"]


@pytest.mark.parametrize("change", ["late", "unowned", "repeat", "hud", "accepted"])
def test_only_new_story_owned_by_an_applied_action_renews_plain_wait(monkeypatch, change):
    now = fake_clock(monkeypatch)
    client = BridgeClient()
    client._track_action_nonce("pick", 7)
    now[0] += 599
    row = dict(type="dialogue", text="Tide.", action_id=7, _seq=20)
    if change == "late":
        row["late_delivery"] = True
    if change == "unowned":
        row.pop("action_id")
    if change == "repeat":
        client._record_delivered_action_events([(7, 20)])
    if change == "hud":
        row["type"] = "screen_text"
    state = "accepted" if change == "accepted" else "applied"

    def get(*args, **kwargs):
        return 200, dict(transaction=dict(action_id=7, action_nonce="pick",
                                          transaction_state=state, events=[row]))

    client._get = get
    client._wait_action_transaction("pick", timeout=0)
    now[0] += 2
    assert client._next_auto_action_nonce() == "pick"
    assert client._auto_action_nonce_retired["pick"] == "age_cap"


def focus_rows():
    actions = [("Back", ["Rollback"]), ("Auto", ["ToggleField"]),
               ("Log", ["ScrollToBottom", "ShowMenu"]), ("Save", ["ShowMenu"]),
               ("Load", ["ShowMenu"]), ("Options", ["ShowMenu"])]
    return [dict(id="bar:" + label, display_label=label, screen="_focus_list", index=i,
                 source="button", type="nav" if "ShowMenu" in names else "other",
                 action_names=names, action_strs=names)
            for i, (label, names) in enumerate(actions, 1)]


def test_a_long_title_transition_delivers_the_opening_or_an_instruction(monkeypatch):
    _, _, ctx, result = play(monkeypatch, start=True)
    text = handlers.render_tool_result_text(result)
    assert result["transaction_state"] == "settled" and "Clicked 1" in text, text
    if "Tide " not in text:
        assert text.count("wait(") == 1, text
        follow = handlers.handle_tool(ctx, "wait", {"timeout": 12})
        assert handlers.render_tool_result_text(follow).count("Tide ") == 1


def test_a_short_act_limit_beside_navigation_never_promises_a_decision(monkeypatch):
    _, _, _, result = play(monkeypatch, timeout=45)
    text = handlers.render_tool_result_text(result)
    assert "Tide " in text and "current decision" not in text, text
    assert text.count("wait(") == 1 and text.index("Note: No choice yet") > text.rindex("Tide "), text


def test_wait_after_short_act_reports_the_deadline_until_a_menu_arrives(monkeypatch):
    import json
    from vnflight import mcp

    now, p, ctx, _ = play(monkeypatch, timeout=45)

    def read():
        result = handlers.handle_tool(ctx, "wait", {"timeout": 30, "format": "json"})
        return [json.loads(mcp._mcp_result_text("wait", {"format": fmt}, result, "text"))
                for fmt in ("debug", "json")]

    start = now[0]
    debug, friendly = read()
    assert now[0] >= start + 30 and debug["story"] and not debug.get("pending")
    assert debug["transaction_state"] == "applied" and debug["transaction_pending"]
    assert debug["ended_by"] == debug["stop_reason"] == "deadline"
    assert friendly["wait"] == {"ended_by": "deadline", "timed_out": True}
    assert friendly["action_outcome"] == "applied"

    p.game.set_pending_request(dict(type="choice_request", id="next", choices=["Swim", "Stay"]))
    debug, friendly = read()
    assert debug["ended_by"] == "decision" and not debug["transaction_pending"]
    assert friendly["wait"] == {"ended_by": "decision", "timed_out": False}
    assert friendly["pending"] and not ctx.client._active_action_nonces
