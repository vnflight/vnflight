"""Decision ownership through composed act and wait replies."""
import json
import threading

import pytest

from transcript_fakes import Fake, ProbeClient
from scripted_game import call, game, running_bridge  # noqa: F401
from vnflight import handlers, mcp, format as vf
from vnflight.bridge import GameState


def test_identical_answers_and_an_unchanged_hud_cannot_rebind_the_question(game, monkeypatch):
    g = game("turn")
    g.ev("narration", text="Start now?")
    g.menu("base", ["Begin", "End"])
    assert "Begin" in call(g.ctx, "wait", {"timeout": 3})[1]

    def menu(rid):
        g.seq += 1
        rows = [dict(id=str(i), source="choice", type="choice", index=i,
                     display_label=label, choice_index=i)
                for i, label in enumerate(["Yes", "No"], 1)]
        g.state.set_pending_request(dict(id=rid, type="choice_request", choices=["Yes", "No"],
            timeline_serial=0, interactions=rows, _source_id=g.sid, _shim_instance=g.sid,
            _source_lane="story", _source_seq=g.seq))

    def first(g, cmd):
        g.ack_choice(cmd, "Begin")
        g.ev("narration", text="Save your friend?")
        g.frame([dict(id="hud:Inventory", screen="hud", index=1, display_label="Inventory",
                      type="other", source="button", action_strs=["Show screen=bag"])], new=True)
        menu("first")

    g.script["act"] = first
    check = handlers._withhold_act_decision_behind_unread_story

    def switch(ctx, result, params):
        check(ctx, result, params)
        if g.state.pending_request and g.state.pending_request["id"] == "first":
            g.ev("choice_resolved", request_id="first", id="first", label="No", resolved_by="player")
            g.ev("narration", text="Abandon your friend?")
            menu("second")

    with monkeypatch.context() as mp:
        mp.setattr(handlers, "_withhold_act_decision_behind_unread_story", switch)
        _, text, _ = call(g.ctx, "act", {"target": "1", "timeout": 8})
    assert "Save your friend?" in text and "Abandon your friend?" not in text
    assert g.state.pending_request["id"] == "second"
    sent = threading.Event()
    g.script["act"] = lambda g, cmd: sent.set()
    again, response, _ = call(g.ctx, "act", {"target": "1", "wait": False})
    assert not sent.wait(.5), (response, again, g.log[-1])


@pytest.mark.parametrize("consumed", [False, True])
def test_act_json_cannot_restore_an_unavailable_decision_from_nested_wait(monkeypatch, consumed):
    state = GameState()
    state.push_event(dict(type="context", context="in_game"))

    def menu(rid, question):
        state.push_event(dict(type="narration", text=question))
        labels = ["Yes", "No"]
        rows = [dict(id=str(i), source="choice", type="choice", index=i,
                     display_label=label, action_strs=["Return(%s)" % i])
                for i, label in enumerate(labels, 1)]
        state.set_pending_request(dict(type="choice_request", id=rid, choices=labels,
                                       timeline_serial=1, interactions=rows))
        state.push_event(dict(type="game_state", choices=labels, interactions=rows,
                              choice_request_id=rid, timeline_serial=1))

    menu("base", "Earlier line.")
    client = ProbeClient(Fake())
    client.state = lambda **kw: state.get_state()
    client.game_state = lambda **kw: client.state().get("game_state")
    client.cursor = state.get_state()["event_counter"]
    ctx = handlers.HandlerContext(client, output_format="json")
    handlers.handle_tool(ctx, "state", {})

    def settle(ctx, result, params, **kw):
        if consumed:
            nested = handlers.handle_state(ctx, dict(_suppress_details=True))
            nested.update(text="You said Yes.")
        else:
            menu("first", "Save your friend?")
            data = handlers._build_decision_state_data(client.state())
            nested = vf.format_state_text(data, verbose=True, fmt="json")
            nested["_data"] = data
        handlers._adopt_settle_render(result, nested, stale_scrape_risk=False)

    monkeypatch.setattr(handlers, "_settle_wait_after_action", settle)
    client.act_transaction = lambda *a, **kw: dict(ok=True, success=True, transaction_state="settled",
                                                  resolved_as="choice", label="Next", action_nonce="n")
    result = handlers.handle_tool(ctx, "act", dict(target="1", result_timeout=.8))
    reply = json.loads(mcp._mcp_result_text("act", {}, result, "json"))
    assert not reply.get("pending") and not reply.get("controls")
    assert reply["action_outcome"] == "applied"
    if consumed:
        assert reply["text"] == "You said Yes."
        assert "No choice yet" not in reply["warning"] and "wait" in reply["warning"]
    else:
        assert reply["unread_story"]


def test_caption_read_ignores_non_row_controls():
    handlers._read_caption_at_story_window(None, dict(_ended_by="story_window",
        action_nonce="a", transaction_state="applied", controls=[None, "label"]), {})


def test_outage_after_a_stat_update_prints_and_checkpoints_once(monkeypatch, capsys):
    import argparse
    from vnflight import cli

    class DownableClient(ProbeClient):
        down = False

        def _request(self, *args, **kw):
            if self.down:
                self._mark_down()
                self.last_http_status = None
                return 0, None
            return super()._request(*args, **kw)

        def is_up(self):
            return not self.down

    fake = Fake()
    fake.push(type="narration", text="Earlier line.")
    client = DownableClient(fake)
    client.poll(timeout=0)
    fake.push(type="stats_update", changed={"courage": 3})
    real = fake.handle

    def state_then_down(method, params, data):
        fake.hooks.pop("/state")
        query = "&".join("{}={}".format(k, v) for k, v in params.items())
        response = real(method, "http://x/state?" + query, data)
        if "since" in params:
            client.down = True
        else:
            fake.hooks["/state"] = state_then_down
        return response

    fake.hooks["/state"] = state_then_down
    saved = []
    monkeypatch.setattr(cli, "_make_session", lambda *a: client)
    monkeypatch.setattr(cli, "_save_session", lambda *a: saved.append(client.cursor))
    args = argparse.Namespace(json=False, quiet=False, diag=False, verbose=False,
                              games_dir=None, no_stats=False, timeout=2)
    assert cli.cmd_wait(args, None) == 1
    text = capsys.readouterr().out
    assert "courage" in text.lower() and text.count("bridge did not answer") == 1, text
    assert saved == [2]
