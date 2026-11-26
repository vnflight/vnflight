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


def native_menu(admit=True):
    p = scenario()
    p.hud = [button("Journal", "other"), button("Save", "nav")]
    p.menu = [dict(button(label), source="choice", screen="choice")
              for label in ("Leave", "Open")]
    p.event("game_state", interactions=p.menu + p.hud)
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


def test_native_menu_to_new_map_uses_short_structural_grace(monkeypatch):
    now = fake_clock(monkeypatch)
    p = native_menu()
    receipt = complete(p)
    p.event("game_state", interactions=p.hud + [button("Habitat"), button("Lab")])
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
    "wrong_timeline", "unlabelled", "same_request_label"])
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


@pytest.mark.parametrize("proven_boundary", [True, False])
def test_public_act_returns_proven_map_without_empty_story_probe(monkeypatch, proven_boundary):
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
                execution_pending=False)
        p.event("choice_resolved", request_id="menu", label="Leave")
        rows = p.hud + [button("Lab"), button("Habitat")]
        p.event("game_state", interactions=[dict(row, index=i + 1) for i, row in enumerate(rows)])
        if not proven_boundary:
            p.game._act_transactions[nonce[0]].pop("settled_by", None)
        return 200, dict(receipt, ok=True, success=True)

    client._get = get
    client._post = post
    ctx = handlers.HandlerContext(client)
    assert "Leave" in str(handlers.handle_state(ctx, {"brief": False}))
    result = handlers.handle_act(ctx, {"target": "Leave", "timeout": 20})
    assert result["ok"] and result["transaction_state"] == "settled", result
    assert "Lab" in str(result) and "Habitat" in str(result), result
    if proven_boundary:
        assert now[0] - 1000 < 5, "A proven map must not trigger the empty-story probe"
    else:
        assert now[0] - 1000 >= 8, "Without the boundary proof the conservative probe must remain"
