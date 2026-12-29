"""A private read must never retarget an answer to an unseen prompt."""
import json

import pytest

from inmem_bridge_helpers import _inmem_bridge_client
from vnflight import cli
from vnflight.handlers import HandlerContext, handle_tool
from vnflight.lib import ClientState


@pytest.fixture
def prompt(tmp_path, monkeypatch):
    from scripted_game import install_virtual_host_clock

    # These reads exercise prompt ordering, not real dispatch latency.
    install_virtual_host_clock(monkeypatch)
    manager, client, shim, *_ = _inmem_bridge_client(tmp_path, "shown-input")
    game = manager.get(client.credential.binding.slot_id)
    try:
        assert shim("POST", "request", dict(type="input_request", id="pin",
                                            prompt="PIN?", masked=True))[0] == 200
        yield HandlerContext(client, output_format="json"), game, shim
    finally:
        game._durability.close()
        game._close_log()


def replace_prompt(shim):
    assert shim("POST", "event", dict(type="input_resolved", request_id="pin",
                                      success=False, masked=True,
                                      reason="A native text input took over the interaction."))[0] == 200
    assert shim("POST", "request", dict(type="input_request", id="destination",
                                        prompt="Destination?"))[0] == 200


def direct_prompt(client, read):
    if read == "wait":
        return client.wait(timeout=.4).pending
    if read == "state":
        return client.state()["pending_request"]
    return client.pending()


@pytest.mark.parametrize("read", ["wait", "state", "pending"])
@pytest.mark.parametrize("same_id", [False, True])
def test_direct_input_tracks_only_the_last_public_question(prompt, read, same_id):
    from vnflight.presented_table import private_read

    ctx, game, shim = prompt
    client = ctx.client
    assert direct_prompt(client, read)["prompt"] == "PIN?"
    if same_id:
        assert shim("POST", "request", dict(type="input_request", id="pin",
                                            prompt="Destination?", masked=True))[0] == 200
    else:
        replace_prompt(shim)
    target = "pin" if same_id else "destination"
    with private_read(client):
        assert direct_prompt(client, read)["prompt"] == "Destination?"
    for _ in range(2):
        result = client.input_text("fake-secret", wait=False)
        assert result["reason"] == "input_prompt_changed" and result["accepted"] is False
        assert game.consume_action(target) is None
    assert direct_prompt(client, read)["prompt"] == "Destination?"
    assert client.input_text("Home", wait=False)["accepted"]
    assert game.consume_action(target)["text"] == "Home"


@pytest.mark.parametrize("read", ["wait", "state", "pending"])
def test_raw_python_probe_does_not_authorize_handler(prompt, read):
    ctx, game, shim = prompt
    assert handle_tool(ctx, "wait", {"timeout": .4})["pending"]["masked"]
    replace_prompt(shim)
    assert direct_prompt(ctx.client, read)["id"] == "destination"
    result = handle_tool(ctx, "input_text", {"text": "fake-secret", "wait": False})
    assert result["reason"] == "input_prompt_changed"
    assert game.consume_action("destination") is None


@pytest.mark.parametrize("read", ["wait", "state", "pending"])
def test_composed_probe_does_not_retarget_direct_input(prompt, read):
    from vnflight.presented_table import _COMPOSING_PUBLIC_RESPONSE

    ctx, game, shim = prompt
    assert ctx.client.wait(timeout=.4).pending["masked"]
    replace_prompt(shim)
    token = _COMPOSING_PUBLIC_RESPONSE.set(1)
    try:
        assert direct_prompt(ctx.client, read)["id"] == "destination"
    finally:
        _COMPOSING_PUBLIC_RESPONSE.reset(token)
    assert ctx.client.input_text("fake-secret", wait=False)["reason"] == "input_prompt_changed"
    assert game.consume_action("destination") is None


@pytest.mark.parametrize("changed", [False, True])
def test_direct_initial_input_pins_its_own_preflight(prompt, monkeypatch, changed):
    ctx, game, shim = prompt
    post = ctx.client._post

    def submit(path, body, **kwargs):
        if changed:
            assert shim("POST", "request", dict(type="input_request", id="pin",
                                                prompt="Other?", masked=True))[0] == 200
        return post(path, body, **kwargs)

    monkeypatch.setattr(ctx.client, "_post", submit)
    result = ctx.client.input_text("fake-secret", wait=False)
    assert result["accepted"] is not changed
    assert (game.consume_action("pin") is None) is changed
    if changed:
        for retry_id in (None, "pin"):
            retry = ctx.client.input_text("fake-secret", wait=False, request_id=retry_id)
            assert retry["reason"] == "input_prompt_changed"
            assert game.consume_action("pin") is None
        assert ctx.client.pending()["prompt"] == "Other?"
        assert ctx.client.input_text("new", wait=False)["accepted"]
        assert game.consume_action("pin")["text"] == "new"


@pytest.mark.parametrize("request_id", ["", "  ", "\t"])
def test_empty_retry_id_cannot_default_to_the_current_question(prompt, request_id):
    ctx, game, _ = prompt
    assert ctx.client.pending()["id"] == "pin"
    reply = ctx.client.input_text("old", request_id=request_id, wait=False)
    assert reply["reason"] == "invalid_arguments" and reply["accepted"] is False
    assert not ctx.client._pending_input and game.consume_action("pin") is None
    assert ctx.client.input_text("new", wait=False)["accepted"]


def test_direct_historical_lookup_cannot_start_a_late_prompt(prompt, monkeypatch):
    ctx, game, shim = prompt
    client = ctx.client
    assert shim("POST", "event", dict(type="input_resolved", request_id="pin",
                                      success=False, masked=True,
                                      reason="A native text input took over the interaction."))[0] == 200
    assert game.get_pending_request() is None
    get = client._get

    def turn_over(path, **kwargs):
        if path == "/input-result" and game.get_pending_request() is None:
            assert shim("POST", "request", dict(type="input_request", id="late",
                                                prompt="Destination?"))[0] == 200
        return get(path, **kwargs)

    monkeypatch.setattr(client, "_get", turn_over)
    for retry in ("late", "late", None):
        result = client.input_text("same", request_id=retry, wait=False)
        assert result["reason"] == "input_prompt_changed" and result["accepted"] is False
        assert game.consume_action("late") is None
    assert client.pending()["id"] == "late"
    assert client.input_text("fresh", wait=False)["accepted"]
    assert game.consume_action("late")["text"] == "fresh"


@pytest.mark.parametrize("read", ["wait", "state", "pending", "poll", "handler_after_poll"])
@pytest.mark.parametrize("retry", [False, True])
def test_raw_successor_can_receive_identical_text_without_stealing_retry(prompt, read, retry):
    ctx, game, shim = prompt
    client = ctx.client
    assert handle_tool(ctx, "wait", {"timeout": .4})["pending"]["masked"]
    assert handle_tool(ctx, "input_text", {"text": "same", "wait": False})["input_pending"]
    action = game.consume_action("pin")
    game.push_event(dict(type="input_resolved", request_id="pin", masked=True,
                         input_nonce=action["input_nonce"], success=True, resolved_by="external"))
    assert shim("POST", "request", dict(type="input_request", id="next",
                                        prompt="Again?"))[0] == 200
    if read in ("poll", "handler_after_poll"):
        assert client.poll(timeout=0)[-1]["prompt"] == "Again?"
    else:
        assert direct_prompt(client, read)["prompt"] == "Again?"
    params = dict(text="same", wait=False)
    if retry:
        params["request_id"] = "pin"
    result = (handle_tool(ctx, "input_text", params) if read == "handler_after_poll"
              else client.input_text(**params))
    if retry:
        assert result["request_id"] == "pin" and result["confirmed"]
        assert game.consume_action("next") is None
    else:
        assert result["request_id"] == "next" and result["accepted"]
        assert game.consume_action("next")["text"] == "same"


@pytest.mark.parametrize("read", ["wait", "state"])
def test_unseen_turnover_without_story_requires_public_read(prompt, read):
    ctx, game, shim = prompt
    if read == "state":
        ctx.client.poll(timeout=0)
    assert handle_tool(ctx, read, {"timeout": .4})["pending"]["masked"]
    replace_prompt(shim)
    for _ in range(2):
        reply = handle_tool(ctx, "input_text", {"text": "fake-secret", "wait": False})
        assert reply["reason"] == "input_prompt_changed" and reply["accepted"] is False
        assert "wait" in reply["error"] and "fake-secret" not in str(reply)
        assert game.consume_action("destination") is None
        assert ctx.client._pending_input is None
    assert handle_tool(ctx, "wait", {"timeout": .4})["pending"]["id"] == "destination"
    assert handle_tool(ctx, "input_text", {"text": "Home", "wait": False})["accepted"]
    assert game.consume_action("destination")["text"] == "Home"


@pytest.mark.parametrize("direct", [True, False])
@pytest.mark.parametrize("raw", [True, False])
def test_reset_during_preflight_cannot_authorize_a_second_attempt(prompt, direct, raw):
    ctx, game, _ = prompt
    if raw:
        assert ctx.client.poll(timeout=0)[-1]["prompt"] == "PIN?"
    else:
        handle_tool(ctx, "wait", {"timeout": .4})
    assert game.reset()
    assert game.set_pending_request(dict(type="input_request", id="destination", prompt="Destination?"))
    for _ in range(2):
        reply = (ctx.client.input_text("fake-secret", wait=False) if direct else
                 handle_tool(ctx, "input_text", {"text": "fake-secret", "wait": False}))
        assert reply["reason"] == "input_prompt_changed"
        assert ctx.client.presented_decision is None
        assert game.consume_action("destination") is None
    assert handle_tool(ctx, "state", {})["pending"]["id"] == "destination"
    assert handle_tool(ctx, "input_text", {"text": "Home", "wait": False})["accepted"]
    assert game.consume_action("destination")["text"] == "Home"


def test_first_private_read_cannot_authorize_a_prompt(prompt):
    ctx, game, _ = prompt
    for _ in range(2):
        reply = handle_tool(ctx, "input_text", {"text": "fake-secret", "wait": False})
        assert not reply["accepted"]
        assert game.consume_action("pin") is None
    assert handle_tool(ctx, "state", {})["pending"]["masked"]
    assert handle_tool(ctx, "input_text", {"text": "fake-secret", "wait": False})["accepted"]


def test_retry_id_cannot_start_a_new_attempt_at_unseen_prompt(prompt):
    ctx, game, shim = prompt
    handle_tool(ctx, "wait", {"timeout": .4})
    replace_prompt(shim)
    reply = handle_tool(ctx, "input_text", {"text": "fake-secret", "wait": False,
                                           "request_id": "destination"})
    assert reply["reason"] == "input_prompt_changed" and reply["accepted"] is False
    assert game.consume_action("destination") is None


@pytest.mark.parametrize("read", ["poll", "wait", "pending", "state"])
@pytest.mark.parametrize("replaced", [True, False])
def test_sections_cannot_reset_raw_input_to_a_first_submission(prompt, read, replaced):
    ctx, game, shim = prompt
    client = ctx.client
    button = dict(label="Done", screen="form", actions=["Return"])
    assert shim("POST", "event", dict(type="game_state", screen_buttons=[button]))[0] == 200
    assert any(row.get("prompt") == "PIN?" for row in client.poll(timeout=0))
    if read != "poll":
        assert direct_prompt(client, read)["prompt"] == "PIN?"
    if replaced:
        replace_prompt(shim)
    shown = handle_tool(ctx, "sections", {"show": "OTHER"})
    assert shown["buttons"] == {"other": ["Done"]} and "pending" not in shown
    reply = client.input_text("fake-secret", wait=False)
    if replaced:
        assert reply["reason"] == "input_prompt_changed" and reply["accepted"] is False
        assert game.consume_action("destination") is None
        assert client.pending()["id"] == "destination"
        assert client.input_text("fresh", wait=False)["accepted"]
        assert game.consume_action("destination")["text"] == "fresh"
    else:
        assert reply["accepted"]
        assert game.consume_action("pin")["text"] == "fake-secret"


@pytest.mark.parametrize("change", [{}, {"prompt": "Home?"}, {"prompt_unverified": True}])
def test_sections_cannot_publish_a_privately_read_question(prompt, change):
    ctx, game, shim = prompt
    button = dict(label="Done", screen="form", actions=["Return"])
    assert shim("POST", "event", dict(type="game_state", screen_buttons=[button]))[0] == 200
    assert handle_tool(ctx, "wait", {"timeout": .4})["pending"]["prompt"] == "PIN?"
    request = dict(type="input_request", id="pin", prompt="PIN?", masked=True)
    assert shim("POST", "request", {**request, **change})[0] == 200
    for _ in range(2):
        shown = handle_tool(ctx, "sections", {"show": "OTHER"})
        assert shown["buttons"] == {"other": ["Done"]} and "pending" not in shown
    answer = handle_tool(ctx, "input_text", {"text": "fake-secret", "wait": False})
    if change:
        assert answer["reason"] == "input_prompt_changed" and answer["accepted"] is False
        assert game.consume_action("pin") is None
        assert handle_tool(ctx, "state", {})["pending"]["id"] == "pin"
        answer = handle_tool(ctx, "input_text", {"text": "fresh", "wait": False})
    assert answer["accepted"]
    assert game.consume_action("pin")["text"] == ("fresh" if change else "fake-secret")


@pytest.mark.parametrize("built", [False, True])
def test_same_id_enrichment_after_last_read_is_refused_at_admission(prompt, monkeypatch, built):
    if built:
        import runpy
        from pathlib import Path
        import inmem_bridge_helpers

        root = Path(__file__).resolve().parents[1]
        artifact = runpy.run_path(str(root / "dist/vnflight.py"), run_name="artifact_test")
        monkeypatch.setattr(inmem_bridge_helpers, "BridgeHandler", artifact["BridgeHandler"])

    ctx, game, shim = prompt
    handle_tool(ctx, "wait", {"timeout": .4})
    post = ctx.client._post
    calls = []

    def enrich_then_send(path, body, **kwargs):
        assert path == "/act"
        calls.append(body["input_prompt_fingerprint"])
        assert "PIN?" not in str(body)
        assert shim("POST", "request", dict(type="input_request", id="pin",
                                            prompt="New question?", masked=True))[0] == 200
        return post(path, body, **kwargs)

    monkeypatch.setattr(ctx.client, "_post", enrich_then_send)
    reply = handle_tool(ctx, "input_text", {"text": "fake-secret", "wait": False})
    assert len(calls) == 1 and len(calls[0]) == 64
    assert reply["reason"] == "input_prompt_changed" and reply["accepted"] is False
    assert reply["action_outcome"] == "refused" and "fake-secret" not in str(reply)
    assert game.consume_action("pin") is None
    assert ctx.client._pending_input is None


def test_replay_checks_accepted_attempt_before_live_prompt(prompt):
    ctx, game, _ = prompt
    handle_tool(ctx, "wait", {"timeout": .4})
    assert handle_tool(ctx, "input_text", {"text": "fake-secret", "wait": False})["accepted"]
    body = dict(ctx.client._pending_input["body"])
    action = game.consume_action("pin")
    game.push_event(dict(type="input_resolved", request_id="pin", masked=True,
                         input_nonce=action["input_nonce"], success=True, resolved_by="external"))
    assert game.set_pending_request(dict(type="input_request", id="destination", prompt="Destination?"))
    code, response = ctx.client._post("/act", body)
    assert code == 200 and response["confirmed"]
    assert game.consume_action("destination") is None


@pytest.mark.parametrize("change", ["masked", "prompt", "instance_id", "reset_generation", "timeline_serial"])
@pytest.mark.parametrize("read_number", [1, 2])
def test_same_id_change_before_either_read_never_posts(prompt, monkeypatch, change, read_number):
    ctx, game, _ = prompt
    handle_tool(ctx, "wait", {"timeout": .4})
    state = ctx.client.state
    calls = 0

    def changed(**kwargs):
        nonlocal calls
        calls += 1
        raw = state(**kwargs)
        if calls == read_number:
            if change in ("masked", "prompt"):
                raw["pending_request"][change] = False if change == "masked" else "Home?"
            elif change == "timeline_serial":
                raw["decision"][change] = 123
            else:
                raw[change] = raw["decision"][change] = 42
        return raw

    monkeypatch.setattr(ctx.client, "state", changed)
    monkeypatch.setattr(ctx.client, "_post", lambda *a, **k: pytest.fail("unexpected post"))
    reply = handle_tool(ctx, "input_text", {"text": "fake-secret", "wait": False})
    assert reply["reason"] == "input_prompt_changed"
    assert game.consume_action("pin") is None


def test_cli_checkpoint_preserves_shown_prompt(prompt, tmp_path, monkeypatch, capsys):
    ctx, game, shim = prompt
    client = ctx.client
    args = cli.build_parser().parse_args(["--json", "--debug-json", "input", "fake-secret", "--timeout", ".3"])
    handle_tool(ctx, "wait", {"timeout": .4})
    cli._save_session(client, args, ClientState(str(tmp_path)), strict=True)
    replace_prompt(shim)
    monkeypatch.setattr(cli, "_select_cli_session", lambda *_: type(client)(
        client.bridge_url, credential=client.credential))
    assert cli.cmd_input(args, ClientState(str(tmp_path))) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "input_prompt_changed"
    assert game.consume_action("destination") is None
    assert "fake-secret" not in str(ClientState(str(tmp_path)).data)


@pytest.mark.parametrize("explicit", [False, True])
def test_retry_retains_the_original_request(prompt, explicit):
    ctx, game, shim = prompt
    handle_tool(ctx, "wait", {"timeout": .4})
    params = {"text": "fake-secret", "wait": False}
    assert handle_tool(ctx, "input_text", params)["input_pending"]
    action = game.consume_action("pin")
    assert action["text"] == "fake-secret"
    game.push_event(dict(type="input_resolved", request_id="pin", masked=True,
                         input_nonce=action["input_nonce"], success=True, resolved_by="external"))
    assert shim("POST", "request", dict(type="input_request", id="destination",
                                        prompt="Destination?"))[0] == 200
    if explicit:
        params["request_id"] = "pin"
    result = handle_tool(ctx, "input_text", params)
    assert result["confirmed"] and result["request_id"] == "pin"
    assert game.consume_action("destination") is None


@pytest.mark.parametrize("all_rows", [False, True])
def test_cli_raw_poll_pins_the_printed_question(prompt, tmp_path, monkeypatch, capsys, all_rows):
    ctx, game, shim = prompt
    client = ctx.client
    monkeypatch.setattr(cli, "_select_cli_session", lambda *_: type(client)(
        client.bridge_url, credential=client.credential))

    def run(command, *args):
        parsed = cli.build_parser().parse_args(["--json", "--debug-json", command, *args])
        status = getattr(cli, "cmd_" + command)(parsed, ClientState(str(tmp_path)))
        return status, json.loads(capsys.readouterr().out)

    code, raw = run("poll", *(["--all"] if all_rows else []))
    assert code == 0 and raw["events"][-1]["prompt"] == "PIN?"
    assert shim("POST", "request", dict(type="input_request", id="pin",
                                        prompt="Home?", masked=True))[0] == 200
    assert raw["events"][-1]["_seq"] == game.pending_request["_seq"]
    for _ in range(2):
        code, reply = run("input", "fake-secret", "--timeout", ".2")
        assert code == 1 and reply["reason"] == "input_prompt_changed"
        assert game.consume_action("pin") is None
    assert run("state")[1]["pending"]["prompt"] == "Home?"
    assert run("input", "Home", "--timeout", ".2")[1]["accepted"]
    assert game.consume_action("pin")["text"] == "Home"


@pytest.mark.parametrize("direct", [True, False])
def test_raw_poll_compares_printed_row_even_when_already_enriched(prompt, direct):
    ctx, game, shim = prompt
    assert shim("POST", "request", dict(type="input_request", id="pin",
                                        prompt="Home?", masked=True))[0] == 200
    assert ctx.client.poll(timeout=0)[-1]["prompt"] == "PIN?"
    reply = (ctx.client.input_text("fake-secret", wait=False) if direct else
             handle_tool(ctx, "input_text", {"text": "fake-secret", "wait": False}))
    assert reply["reason"] == "input_prompt_changed"
    assert game.consume_action("pin") is None


@pytest.mark.parametrize("changed", [True, False])
def test_private_poll_cannot_grant_a_prompt(prompt, changed):
    from vnflight.settle import poll_preserving_events

    ctx, game, _ = prompt
    assert poll_preserving_events(ctx.client)[-1]["prompt"] == "PIN?"
    assert ctx.client.cursor == 1
    reply = handle_tool(ctx, "input_text", {"text": "fake-secret", "wait": False})
    assert reply["reason"] == "input_prompt_changed"
    assert game.consume_action("pin") is None
    assert ctx.client.poll(timeout=0)[-1]["prompt"] == "PIN?"
    if changed:
        assert game.set_pending_request(dict(type="input_request", id="pin", prompt="Home?", masked=True))
    reply = handle_tool(ctx, "input_text", {"text": "fake-secret", "wait": False})
    assert reply["accepted"] is not changed
    assert (game.consume_action("pin") is None) is changed


def test_unverified_restore_keeps_raw_poll_fence(prompt):
    from vnflight.presented_table import restore_shown_decision, shown_decision_snapshot

    ctx, game, _ = prompt
    client = ctx.client
    assert client.poll(timeout=0)[-1]["prompt"] == "PIN?"
    saved = shown_decision_snapshot(client)
    assert game.reset()
    assert game.set_pending_request(dict(type="input_request", id="dest", prompt="Destination?"))
    replacement = type(client)(client.bridge_url, credential=client.credential)
    replacement.instance_id = game.instance_id
    replacement._instance_reset_generation = game.reset_generation
    restore_shown_decision(replacement, saved, verified=False)
    assert replacement.input_text("old", wait=False)["reason"] == "input_prompt_changed"
    assert game.consume_action("dest") is None
    assert replacement.wait(timeout=.5).pending["id"] == "dest"
    assert replacement.input_text("Home", wait=False)["accepted"]
    assert game.consume_action("dest")["text"] == "Home"


def _menu_to_input(prompt, *, settled):
    ctx, game, shim = prompt
    client = ctx.client
    assert shim("POST", "event", dict(type="input_resolved", request_id="pin",
                                       success=True, masked=True))[0] == 200
    assert shim("POST", "request", dict(type="choice_request", id="menu", timeline_serial=1,
                                       choices=[{"index": 1, "label": "Ask"}]))[0] == 200
    assert client.wait(timeout=.5).pending["id"] == "menu"
    nonce = client.act(1)["action_nonce"]
    assert shim("GET", "command")[1]["command"]["nonce"] == nonce
    aid = game._act_transactions[nonce]["action_id"]
    if settled:
        assert shim("POST", "event", dict(type="command_result", command="act", nonce=nonce,
                                         success=True, resolved_as="choice"))[0] == 200
    assert shim("POST", "event", dict(type="choice_resolved", request_id="menu",
                                     action_nonce=nonce, action_id=aid, timeline_serial=2, success=True))[0] == 200
    assert shim("POST", "request", dict(type="input_request", id="next", prompt="Where?",
                                       timeline_serial=2, action_id=aid))[0] == 200
    return nonce


def test_input_timelines_stay_private_while_successor_remains_answerable(prompt):
    from vnflight.act_settle_handlers import _probe_act_resolution

    ctx, game, _ = prompt
    nonce = _menu_to_input(prompt, settled=True)
    internal = {"input_event_timeline", "settled_input_timeline"}
    assert internal <= ctx.client.action_transaction(nonce).keys()
    act = _probe_act_resolution(ctx, {"action_nonce": nonce, "transaction_state": "accepted"})
    assert act["resolved_as"] == "choice"
    wait = handle_tool(ctx, "wait", {"action_nonce": nonce, "timeout": 2})
    assert wait["transaction"]["action_nonce"] == nonce
    assert internal.isdisjoint(act)
    assert internal.isdisjoint(wait["transaction"])
    assert internal.isdisjoint(wait)
    assert handle_tool(ctx, "input_text", {"text": "Home", "wait": False})["accepted"]
    assert game.consume_action("next")["text"] == "Home"


@pytest.mark.parametrize("route", ["scoped", "settled", "prefetch", "ordinary"])
def test_direct_wait_pins_successor_input_on_its_own_timeline(prompt, route):
    ctx, game, _ = prompt
    client = ctx.client
    nonce = _menu_to_input(prompt, settled=route == "settled")
    if route == "prefetch":
        from vnflight.presented_table import poll_unpublished
        client._hold_events(poll_unpublished(client, timeout=0))
    reply = client.wait(action_nonce=nonce if route in ("scoped", "settled") else None, timeout=2)
    if route == "settled":
        assert reply.pending["id"] == "next"
    else:
        assert (reply.pending or reply.events[-1])["id"] == "next"
    assert client.input_text("Home", wait=False)["accepted"]
    assert game.consume_action("next")["text"] == "Home"


def test_final_prefetched_line_and_empty_ended_tail_close_in_same_wait(prompt, monkeypatch):
    ctx, game, shim = prompt
    client = ctx.client
    assert shim("POST", "event", dict(type="dialogue", text="Last line."))[0] == 200
    state = client.state()
    client.cursor = state["event_counter"]
    client._hold_events([state["transcript"][-1]])
    get = client._get

    def ended(path, **kwargs):
        code, data = get(path, **kwargs)
        if path == "/state":
            assert not data["transcript"]
            data = dict(data, status="ended", process="gone", reservation_ended=True, pending_request=None)
        return code, data

    monkeypatch.setattr(client, "_get", ended)
    reply = client.wait(timeout=0)
    assert [row["text"] for row in reply.events] == ["Last line."]
    assert reply.stream_closed and client._stream_closed_seen and client.reservation_ended
    assert client._stream_process == "gone" and not client._prefetched_events


def test_private_prefetch_keeps_pending_and_event_timeline_separate(prompt):
    from vnflight.presented_table import poll_unpublished, private_read

    ctx, game, shim = prompt
    client = ctx.client
    assert client.wait(timeout=.5).pending["id"] == "pin"
    assert shim("POST", "event", dict(type="input_resolved", request_id="pin",
                                       success=True, masked=True, timeline_serial=2))[0] == 200
    assert shim("POST", "request", dict(type="input_request", id="dest", prompt="Next?",
                                        timeline_serial=2))[0] == 200
    with private_read(client):
        client._hold_events(poll_unpublished(client, timeout=0))
    reply = client.wait(timeout=0)
    assert reply.pending["id"] == reply.events[-1]["id"] == "dest"
    assert client.input_text("Home", wait=False)["accepted"]
    assert game.consume_action("dest")["text"] == "Home"
