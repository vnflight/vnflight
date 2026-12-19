"""Native menu -> adapter map settles on evidence, never a missing old menu."""
import pytest

from test_cross_boundary_regressions import queued_act
from test_settlement_truth import fake_clock
from test_target_activation_settlement import scenario
from vnflight import handlers
from vnflight.client import BridgeClient


def button(label, kind="choice", **extra):
    return dict(id="map:" + label, display_label=label, type=kind,
                source="button", screen="map", category="choices" if kind == "choice" else "other", **extra)


def native_menu(admit=True, **frame):
    p = scenario()
    p.hud = [button("Journal", "other"), button("Save", "nav")]
    p.menu = [dict(button(label), source="choice", screen="choice")
              for label in ("Leave", "Open")]
    p.event("game_state", interactions=p.menu + p.hud, **frame)
    p.game.set_pending_request(dict(type="choice_request", id="menu",
                                   choices=["Leave", "Open"]))
    if admit:
        queued_act(p.game)
        assert p.game.consume_command()["nonce"] == "one"
        p.event("command_result", command="act", nonce="one", success=True,
                execution_pending=True, resolved_as="choice")
    return p


def complete(p):
    receipt = p.event("command_result", command="act", nonce="one",
                      success=True, execution_pending=False)
    p.event("choice_resolved", request_id="menu", label="Leave")
    p.event("narration", text="The crates are left untouched.")
    return receipt


@pytest.mark.parametrize("kind", ["choice", "topic"])
def test_native_menu_to_new_map_uses_short_structural_grace(monkeypatch, kind):
    now = fake_clock(monkeypatch)
    p = native_menu()
    receipt = complete(p)
    p.event("game_state", interactions=p.hud + [button("Habitat", kind), button("Lab", kind)])
    now[0] += 1
    transaction = p.game.get_action_transaction("one")
    assert transaction["transaction_state"] == "settled"
    assert not transaction.get("click_executed")  # Native choice is not a widget click.
    assert "choice_render_floor" not in transaction
    assert p.game._act_transactions["one"]["choice_render_floor"][1] == receipt["_source_seq"]
    assert any(e.get("text") == "The crates are left untouched."
               for e in transaction["events"])


@pytest.mark.parametrize("case", ["blank", "hud", "hud_removed", "hud_reordered",
    "hud_revision", "new_other", "new_nav", "disabled", "is_disabled", "caption",
    "is_caption", "same_menu_new_ids", "pre_receipt_map", "late_pre_receipt_map",
    "wrong_timeline", "unlabelled", "same_request_label", "hidden_topic", "insensitive_topic"])
def test_native_choice_does_not_settle_on_non_successors(monkeypatch, case):
    now = fake_clock(monkeypatch)
    p = native_menu()
    rows = list(p.hud)
    if case == "blank": rows = []
    elif case == "hud_removed": rows = rows[:1]
    elif case == "hud_reordered": rows.reverse()
    elif case == "hud_revision": rows = [dict(r, id="rebuilt", binding_revision=99) for r in rows]
    elif case in ("new_other", "new_nav"): rows += [button("Panel", case[4:])]
    elif case in ("disabled", "is_disabled", "caption", "is_caption"):
        rows += [button("Lab", **{case: True})]
    elif case in ("same_menu_new_ids", "same_request_label"):
        rows += [dict(button("Leave"), id="new-id", binding_revision=42)]
    elif case == "hidden_topic": rows += [button("Lab", "topic", hidden=True)]
    elif case == "insensitive_topic": rows += [button("Lab", "topic", sensitive=False)]
    elif case == "unlabelled": rows += [button("")]
    elif case in ("pre_receipt_map", "late_pre_receipt_map", "wrong_timeline"):
        rows += [button("Lab")]
    if case == "pre_receipt_map":
        p.event("game_state", interactions=rows)
    receipt = complete(p)
    extra = {}
    if case == "late_pre_receipt_map": extra["_source_seq"] = receipt["_source_seq"] - 1
    elif case == "wrong_timeline": extra["timeline_serial"] = 1
    p.event("game_state", interactions=rows, **extra)
    now[0] += 1
    assert p.game.get_action_transaction("one")["transaction_state"] != "settled"


@pytest.mark.parametrize("blocked", [dict(disabled=True), dict(hidden=True), dict(is_caption=True),
                                     dict(sensitive=False), dict(enabled=False)])
def test_menu_releases_a_previously_unavailable_topic_in_both_publications(monkeypatch, blocked):
    now = fake_clock(monkeypatch)
    p = native_menu(admit=False)
    topic = button("Habitat", "topic")
    prior = p.menu + p.hud + [dict(topic, **blocked)]
    p.event("game_state", interactions=prior)
    p.game.set_pending_request(dict(type="choice_request", id="menu",
                                    choices=["Leave", "Open"], interactions=prior))
    queued_act(p.game)
    assert p.game.consume_command()["nonce"] == "one"
    p.event("command_result", command="act", nonce="one", success=True,
            execution_pending=True, resolved_as="choice")
    complete(p)
    p.event("game_state", interactions=p.hud + [topic])
    now[0] += 1
    assert p.game.get_action_transaction("one")["transaction_state"] == "settled"


def test_hud_and_dialogue_stay_owned_until_a_real_map_arrives(monkeypatch):
    now = fake_clock(monkeypatch)
    p = native_menu()
    complete(p)
    p.event("game_state", interactions=p.hud)
    now[0] += 2
    assert p.game.get_action_transaction("one")["transaction_state"] == "applied"
    p.event("dialogue", character="Guide", text="The next room is now open.")
    now[0] += 2
    assert p.game.get_action_transaction("one")["transaction_state"] == "applied"
    p.event("game_state", interactions=p.hud + [button("Lab")])
    now[0] += 1
    transaction = p.game.get_action_transaction("one")
    assert transaction["transaction_state"] == "settled"
    assert any(e.get("text") == "The next room is now open."
               for e in transaction["events"])


@pytest.mark.parametrize("kind", ["choice", "topic"])
@pytest.mark.parametrize("proven_boundary", [True, False])
def test_public_act_returns_proven_map_without_empty_story_probe(monkeypatch, proven_boundary, kind):
    now, result = play_native_choice(monkeypatch, kind, proven_boundary)
    assert result["ok"] and result["transaction_state"] == "settled", result
    assert "Lab" in str(result) and "Habitat" in str(result), result
    if kind == "choice":
        # A withheld menu may still occur in internal observations.
        text = handlers.render_tool_result_text(result)
        assert "Lab" in text and "Habitat" in text, text
    if proven_boundary:
        assert now[0] - 1000 < 5, "A proven map must not trigger the empty-story probe"
    else:
        assert now[0] - 1000 >= 8, "Without the boundary proof the conservative probe must remain"


def test_public_startup_choice_returns_the_title_without_a_followup_wait(monkeypatch):
    now, result = play_native_choice(monkeypatch, "title", True)
    assert result["transaction_state"] == "settled"
    assert now[0] - 1000 < 5
    text = handlers.render_tool_result_text(result)
    assert "Begin" in text and "title screen" in text, text
    assert "Nothing new" not in text and "still settling" not in text


def play_native_choice(monkeypatch, kind, proven_boundary):
    now = fake_clock(monkeypatch)
    p = native_menu(admit=False)
    client = BridgeClient("http://127.0.0.1:1")
    nonce = []

    def get(path, params=None, **kwargs):
        state = p.game.get_state(int((params or {}).get("since", 0)))
        if path == "/transaction":
            if "ack" in (params or {}):
                p.game.acknowledge_action_events(nonce[0], params["ack"])
            return 200, {"transaction": p.game.get_action_transaction(nonce[0])}
        return 200, {"/state": state, "/status": {"status": "running"}, "/screen": {"screen": state["screen"]},
                     "/pending": {"pending": state["pending_request"]},
                     "/game-state": {"game_state": state["game_state"]}}[path]

    def post(path, command, **kwargs):
        nonce.append(command["nonce"])
        ok, error, receipt = p.game.submit_command_with_ack(command)
        assert ok, error
        assert p.game.consume_command()["nonce"] == nonce[0]
        p.event("command_result", command="act", nonce=nonce[0], success=True,
                execution_pending=True, resolved_as="choice")
        p.event("command_result", command="act", nonce=nonce[0], success=True,
                execution_pending=False, execution_applied=True,
                click_executed=True, retry_safe=False)
        p.event("choice_resolved", request_id="menu", label="Leave")
        if kind == "title":
            rows = [dict(button("Begin", "nav"), screen="menu", category="navigation",
                         action_names=["Start"], index=1)]
            p.event("screen_content", title_showing=True, main_menu=True, interactions=rows,
                    buttons=[dict(label="Begin", screen="menu", actions=["Start"])])
            p.event("game_state", interactions=rows, title_showing=True)
            return 200, dict(receipt, ok=True, success=True)
        rows = [button(label, kind) for label in ("Lab", "Habitat")]
        if kind == "topic":
            rows = [dict(row, category="topics", screen="nvl", action_names=["Jump"]) for row in rows]
        rows = p.hud + rows
        p.event("game_state", interactions=[dict(row, index=i + 1) for i, row in enumerate(rows)])
        if not proven_boundary:
            p.game._act_transactions[nonce[0]].pop("settled_by", None)
        return 200, dict(receipt, ok=True, success=True)

    client._get = get
    client._post = post
    ctx = handlers.HandlerContext(client)
    assert "Leave" in str(handlers.handle_state(ctx, {"brief": False}))
    return now, handlers.handle_act(ctx, {"target": "Leave", "timeout": 20})


def test_resolved_menu_is_absent_while_game_thread_is_busy():
    p = native_menu(admit=False)
    p.event("game_state", choice_request_id="menu", interactions=p.menu + p.hud)
    p.event("choice_resolved", request_id="menu", label="Leave")
    from vnflight.format import build_state_data
    state = p.game.get_state(0)
    assert not build_state_data(state).get("pending")
    assert [r["display_label"] for r in state["game_state"]["interactions"]] == ["Journal", "Save"]

    p.game.set_pending_request(dict(type="choice_request", id="next", choices=["Leave", "Open"]))
    p.event("game_state", choice_request_id="next", interactions=p.menu + p.hud)
    assert build_state_data(p.game.get_state(0))["pending"]["type"] == "choice"


@pytest.mark.parametrize("awaited", [[], ["map"]])
def test_executed_native_choice_waits_past_auto_skip_then_settles_on_topics(monkeypatch, awaited):
    now = fake_clock(monkeypatch)
    p = native_menu(interaction_serial=1)
    p.event("command_result", command="act", nonce="one", success=True,
            execution_pending=False, execution_applied=True, click_executed=True, retry_safe=False)
    p.event("choice_resolved", request_id="menu", label="Leave")
    p.event("game_state", interactions=p.hud + [button("Continue")], _auto_advancing=True,
            interaction_serial=2, awaited_screens=awaited, modal_screens=awaited)
    now[0] += 1
    assert p.game.get_action_transaction("one")["transaction_state"] == "applied"
    p.event("narration", text="New places.")
    p.event("game_state", interactions=p.hud + [button("Lab", "topic"), button("Park", "topic")])
    now[0] += 1
    result = p.game.get_action_transaction("one")
    assert result["transaction_state"] == "settled"
    assert result["click_executed"]
    assert result["settled_by"] == "native_choice_screen_successor"


@pytest.mark.parametrize("wait_after_action", [True, False])
def test_custom_choice_passes_auto_advancing_modal(monkeypatch, wait_after_action):
    now = fake_clock(monkeypatch)
    p = scenario()
    p.event("game_state", interactions=[button("Leave"), button("Open")],
            interaction_serial=1, awaited_screens=["map"])
    ok, error, _ = p.game.submit_command_with_ack(dict(
        name="act", nonce="one", reset_generation=p.game.reset_generation, args=dict(id="map:Leave")))
    assert ok, error
    assert p.game.consume_command()["nonce"] == "one"
    common = dict(command="act", nonce="one", success=True, resolved_as="button",
                  interaction_type="choice", wait_after_action=wait_after_action)
    p.event("command_result", execution_pending=True, **common)
    p.event("command_result", execution_pending=False, execution_applied=True,
            click_executed=True, retry_safe=False, **common)
    p.event("game_state", interactions=[button("Continue")], _auto_advancing=True,
            interaction_serial=2, awaited_screens=["map"], modal_screens=["map"])
    now[0] += 1
    assert p.game.get_action_transaction("one")["transaction_state"] == "applied"
    p.event("game_state", interactions=[button("North"), button("South")],
            interaction_serial=3, awaited_screens=["map"])
    now[0] += 1
    assert p.game.get_action_transaction("one")["transaction_state"] == "settled"


@pytest.mark.parametrize("case", [
    "title", "disabled", "pre_receipt", "other_timeline", "transition", "info", "quick_menu",
])
def test_choice_to_title_needs_a_drawn_actionable_post_receipt_frame(monkeypatch, case):
    now = fake_clock(monkeypatch)
    p = native_menu()
    receipt = complete(p)
    frame = dict(title_showing=True)
    if case == "pre_receipt":
        frame["_source_seq"] = receipt["_source_seq"] - 1
    if case == "other_timeline":
        frame["timeline_serial"] = 1
    if case == "transition":
        frame["title_showing"] = False
    row = button("Begin", "info" if case == "info" else "nav", disabled=case == "disabled")
    row["screen"] = "quick_menu" if case == "quick_menu" else "menu"
    p.event("game_state", interactions=[row], **frame)
    now[0] += 1
    assert (p.game.get_action_transaction("one")["transaction_state"] == "settled") == (case == "title")
