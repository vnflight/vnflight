import pytest
from test_handlers import _state_with_decision, MockWaitResult
from test_tree_sections import act, sections
from vnflight.client import BridgeClient
from vnflight.handlers import HandlerContext, handle_tool


@pytest.mark.parametrize("with_partial_read", [False, True])
def test_an_idless_partial_read_preserves_category(with_partial_read):
    buttons = [
        dict(label="Crossroads", screen="panel", _category="paths", actions=["Return"]),
        dict(label="Crossroads", screen="hud", _category="navigation", actions=["Return"], annotation="Service passage"),
    ]
    interactions = [dict(row, source="button", type="other", display_label=row["label"], index=i)
                    for i, row in enumerate(buttons, 1)]
    raw = {"status":"running", "game_state":{
        "button_categories":{"paths":{"header":"PATHS"}},
        "screen_buttons":buttons, "interactions": interactions}}
    data = _state_with_decision(raw)
    client = BridgeClient("http://127.0.0.1:1")
    posts = []
    def get(path, **kw):
        return 200, {"/state":data, "/screen":{"screen":{}}, "/pending":{"pending":None},
                     "/game_state":{"game_state":raw["game_state"]}}[path]
    def post(path, cmd, **kw):
        posts.append(cmd)
        return 200, dict(ok=True, success=True, action_id=1, transaction_state="accepted", pending=True)
    def wait(**kw):
        client.state()
        return MockWaitResult()
    client._get, client._post, client.wait = get, post, wait
    ctx = HandlerContext(client=client)
    client.state()
    shown = handle_tool(ctx, "wait", {"timeout":1, "format":"quiet"})
    assert "Crossroads" in shown["buttons"] and "Service" not in shown["buttons"]
    if with_partial_read:
        part = sections(ctx,show="PATHS")
        assert "Crossroads" in part["buttons"] and "Service" not in part["buttons"]
    evidence = [(r.get("screen"),r.get("annotation")) for r in client.presented_decision["interactions"]]
    result = act(ctx,"Service",wait=False)
    assert not posts and ("hud","Service passage") not in evidence, (len(posts), result.get("reason"), evidence)



def idless_context(paths_annotation=None):
    paths = dict(label="Crossroads", screen="panel", _category="paths", actions=["Return"])
    if paths_annotation:
        paths["annotation"] = paths_annotation
    buttons = [paths, dict(label="Crossroads", screen="hud", _category="navigation", actions=["Return"],
                           annotation="Service passage")]
    interactions = [dict(row, source="button", type="other", display_label=row["label"], index=i)
                    for i, row in enumerate(buttons, 1)]
    raw = {"status": "running", "game_state": {
        "button_categories": {"paths": {"header": "PATHS"}},
        "screen_buttons": buttons, "interactions": interactions}}
    data = _state_with_decision(raw)
    client = BridgeClient("http://127.0.0.1:1")
    posts = []

    def get(path, **kw):
        return 200, {"/state": data, "/screen": {"screen": {}}, "/pending": {"pending": None},
                     "/game_state": {"game_state": raw["game_state"]}}[path]

    def post(path, cmd, **kw):
        posts.append(cmd)
        return 200, dict(ok=True, success=True, action_id=1, transaction_state="accepted", pending=True)

    def wait(**kw):
        client.state()
        return MockWaitResult()
    client._get, client._post, client.wait = get, post, wait
    client.state()
    return HandlerContext(client=client), posts


def test_an_unshown_same_label_row_is_not_attributed_to_the_shown_section():
    ctx, posts = idless_context()
    handle_tool(ctx, "wait", {"timeout": 1, "format": "quiet"})
    sections(ctx, show="PATHS")
    result = act(ctx, "Service", wait=False)
    assert not posts
    assert result.get("section") != "PATHS", result
    assert result.get("reason") != "section_changed", result


def test_a_shown_same_label_row_answers_the_same_after_its_own_section_read():
    # This fixture's two id-less rows cannot be submitted by the client at
    # all (stale_numbered_surface either way); the section read must not add
    # a refusal of its own.
    outcomes = []
    for read in (False, True):
        ctx, posts = idless_context("Main road")
        handle_tool(ctx, "wait", {"timeout": 1, "format": "quiet"})
        if read:
            sections(ctx, show="PATHS")
        result = act(ctx, "Main", wait=False)
        outcomes.append((bool(posts), result.get("reason")))
    assert outcomes[0] == outcomes[1], outcomes
    assert outcomes[1][1] not in ("section_changed", "section_closed"), outcomes
