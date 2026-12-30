"""Native URL actions obey operator authority before executing sibling effects."""
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from test_native_focus_actions import focus_setup
from test_shim_static import exec_shim_nodes, shim_nodes
from test_target_activation_settlement import scenario
from vnflight import handlers
from vnflight.shim_schema import EXTERNAL_LINK_RESULT_FIELDS, shim_payload_error


RECORDS = json.loads((Path(__file__).parent / "fixtures/engine_external_actions.json").read_text())
URL = "https://example.invalid/owned-test"


def prepare(monkeypatch, version="8.5.2", factory=None):
    # Action/focus SDK IO is already controlled by the faithful focus fixture.
    p = focus_setup(**({"factory": factory} if factory else {}))
    p.opened = []
    p.original_browser = {}
    for name in ('open', 'open_new', 'open_new_tab'):
        p.original_browser[name] = lambda url, *a, **kw: p.opened.append(url)
        monkeypatch.setattr('webbrowser.' + name, p.original_browser[name])
    native = dict(Action=p.sdk.Action, DictEquality=p.sdk.DictEquality,
                  renpy=p.ns["renpy"])
    exec(compile(RECORDS[version]["source"], RECORDS[version]["path"], "exec"), native)
    p.open_url = native["OpenURL"]
    p.ns["renpy"].store.OpenURL = p.open_url
    p.ns["_vnf_runtime"].action_binding_types = p.ns["_vnf_capture_sdk_action_types"]()
    p.ns['renpy'].exports.open_url = lambda url: p.opened.append(url)
    p.ns['_vnf_sys_mod'] = NS(_vnf_patch_originals={})
    exec_shim_nodes(shim_nodes('_vnf_save_original', '_vnf_guard_hook',
                               classes=('_VNFExceptionState',)), p.ns)
    p.ns['_vnf_exception'] = p.ns['_VNFExceptionState']()
    p.ns['_vnf_install_external_url_guards']()
    p.ns["vnf_player"].external_links = "return"
    def queue():
        public = p.e.publish()
        assert ("Sword" in public.get("buttons", {}).get("navigation", [])
                or any(row["label"] == "Sword" for row in public["controls"]))
        target = next(row for row in public["_decision_interactions"]
                      if row["display_label"] == "Sword")
        p.ns["_vnf_cmd_act"]("act", dict(id=target["id"], nonce="target-hover"))
        assert p.ns["_vnf_runtime"]._vnf_native_action_queue is not None
    p.queue = queue
    return p


@pytest.mark.parametrize("version", RECORDS)
@pytest.mark.parametrize("shape", ["bare", "before", "after", "nested"])
def test_all_native_url_lists_return_before_hover_sound_or_siblings(monkeypatch, version, shape):
    p = prepare(monkeypatch, version)
    url = p.open_url(URL)
    side = p.sdk.Function(lambda: p.effects.append("sibling"))
    p.owner.child.action = {
        "bare": url, "before": [side, url], "after": [url, side],
        "nested": [side, [url, p.open_url(URL + "/two")], side],
    }[shape]
    p.owner.child.hovered = side
    p.queue()
    p.execute()
    assert p.effects == p.opened == []
    assert p.owner.scope["selection"] == "Potion"
    receipts = p.ending()
    assert len(receipts) == 1 and receipts[0]["success"] is True
    assert receipts[0]["urls"] == [URL] + ([URL + "/two"] if shape == "nested" else [])
    assert receipts[0]["external_link_returned"] is True
    assert receipts[0]["opened"] is receipts[0]["click_executed"] is False
    assert receipts[0]["execution_applied"] is False
    assert p.ns["_vnf_runtime"]._vnf_native_action_queue is None
    assert p.ns["renpy"].current_screen() is p.poller


@pytest.mark.parametrize("version", RECORDS)
def test_operator_open_override_runs_the_exact_native_list_in_order(monkeypatch, version):
    p = prepare(monkeypatch, version)
    p.ns["vnf_player"].external_links = "open"
    p.owner.child.action = [
        p.sdk.Function(lambda: p.effects.append(("before", list(p.opened)))),
        p.open_url(URL),
        p.sdk.Function(lambda: p.effects.append(("after", list(p.opened)))),
    ]
    p.queue()
    p.execute()
    assert p.opened == [URL]
    assert p.effects == [("before", []), ("after", [URL])]
    assert p.ending()[0]["success"] is True
    assert "external_link_returned" not in p.ending()[0]
    assert p.ns["_vnf_runtime"].agent_action_depth == 0


@pytest.mark.parametrize("version", RECORDS)
def test_callback_calling_native_url_action_cannot_bypass_default(monkeypatch, version):
    p = prepare(monkeypatch, version)
    def callback():
        p.effects.append("earlier effect")
        p.open_url(URL)()
        p.effects.append("after URL")
    p.owner.child.action = p.sdk.Function(callback)
    p.queue()
    p.execute()
    assert p.effects == ["earlier effect"] and p.opened == []
    receipt = p.ending()[0]
    assert receipt["urls"] == [URL] and receipt["outcome_unconfirmed"] is True
    assert receipt.get('click_executed') is not False
    assert "Earlier action effects may have run" in receipt["error"]
    assert p.ns["_vnf_runtime"].agent_action_depth == 0
    # A later native human action retains the game's behavior.
    p.open_url(URL)()
    assert p.opened == [URL]


@pytest.mark.parametrize('opener', ['open', 'open_new', 'open_new_tab'])
@pytest.mark.parametrize('captured', [False, True])
def test_browser_function_returns_url_before_any_sibling(monkeypatch, opener, captured):
    import webbrowser
    p = prepare(monkeypatch)
    native = p.original_browser[opener] if captured else getattr(webbrowser, opener)
    p.owner.child.action = [p.sdk.Function(lambda: p.effects.append('before')),
                           p.sdk.Function(native, URL)]
    p.queue()
    p.execute()
    assert p.opened == p.effects == []
    receipt, = p.ending()
    assert receipt['urls'] == [URL] and receipt['execution_applied'] is False


@pytest.mark.parametrize('ending', ['normal', 'error'])
def test_swallowed_url_signal_is_reported_without_replacing_game_outcome(monkeypatch, ending):
    p = prepare(monkeypatch)
    def callback():
        p.effects.append('before')
        try:
            p.open_url(URL)()
        except Exception:
            p.effects.append('caught')
        if ending == 'error':
            raise RuntimeError('owned game error after catching the URL')
        p.effects.append('after')
    p.owner.child.action = p.sdk.Function(callback)
    p.queue()
    if ending == 'error':
        with pytest.raises(RuntimeError, match='owned game error after catching'):
            p.execute()
    else:
        p.execute()
    assert p.opened == [] and p.effects[:2] == ['before', 'caught']
    receipt, = p.ending()
    assert receipt.get('urls') == [URL], receipt
    assert receipt.get('click_executed') is not False
    assert receipt['outcome_unconfirmed'] is True
    assert receipt['success'] is (ending == 'normal')
    if ending == 'error':
        assert 'owned game error after catching the URL' in receipt['error']


@pytest.mark.parametrize('opener', ['open', 'open_new', 'open_new_tab'])
def test_installed_browser_guard_is_scoped_to_agent_calls(monkeypatch, opener):
    import webbrowser
    p = prepare(monkeypatch)
    # Re-installation uses the original functions and fresh guards, never a
    # previous run's callbacks. The actual shim installer is exercised here.
    p.ns['_vnf_install_external_url_guards']()
    def callback():
        p.effects.append('before')
        getattr(webbrowser, opener)(URL)
    p.owner.child.action = p.sdk.Function(callback)
    p.queue()
    p.execute()
    assert p.opened == [] and p.effects == ['before']
    receipt, = p.ending()
    assert receipt['urls'] == [URL] and receipt['outcome_unconfirmed']
    assert p.ns['_vnf_runtime'].agent_action_urls is None
    getattr(webbrowser, opener)(URL + '/human')
    p.ns['vnf_player'].external_links = 'open'
    p.ns['_vnf_run_agent_action'](p.sdk.Function(callback))
    assert p.opened == [URL + '/human', URL]
    assert p.ns['_vnf_runtime'].agent_action_urls is None


def test_caught_url_does_not_discard_a_native_choice_return(monkeypatch):
    from test_choice_hover_activation import choice
    p = prepare(monkeypatch, factory=choice)
    def callback():
        try:
            p.open_url(URL)()
        except Exception:
            p.effects.append('caught')
    p.owner.child.action = [p.sdk.Function(callback), p.action]
    p.arm()
    p.tick()
    assert p.effects == ['caught'] and p.opened == []
    assert p.e.p.ends == [2]
    receipt, = p.ending()
    assert receipt['urls'] == [URL] and receipt['click_executed'] is True
    assert receipt['success'] and receipt['outcome_unconfirmed']
    # The callback continued into ChoiceReturn. A blocked URL is extra
    # evidence, not proof that the choice became a harmless navigation button.
    assert receipt.get('resolved_as') != 'button'
    assert receipt.get('interaction_type') != 'nav'
    assert receipt.get('story_entry') is not False


def test_guard_unwinds_on_game_error_and_nested_agent_calls(monkeypatch):
    p = prepare(monkeypatch)
    def nested():
        p.ns["_vnf_run_agent_action"](p.sdk.Function(lambda: 7))
        assert p.ns["_vnf_runtime"].agent_action_depth == 1
        raise RuntimeError("owned game error")
    with pytest.raises(RuntimeError, match="owned game error"):
        p.ns["_vnf_run_agent_action"](p.sdk.Function(nested))
    assert p.ns["_vnf_runtime"].agent_action_depth == 0
    p.ns["renpy"].open_url(URL)
    assert p.opened == [URL]


def test_choice_return_url_does_not_consume_menu_or_apply_presets(monkeypatch):
    from test_choice_hover_activation import choice
    p = prepare(monkeypatch, factory=choice)
    p.owner.child.action = [p.open_url(URL), p.action]
    p.menu["pre_sets"] = {1: [("owned_flag", 1)]}
    p.ns["renpy"].store.owned_flag = 0
    p.arm()
    p.tick()
    assert p.ns["renpy"].store.owned_flag == 0
    assert p.e.p.ends == [] and p.opened == []
    assert p.ending()[0]["external_link_returned"] is True
    assert p.ending()[0]["resolved_as"] == "button"
    assert p.menu["frame"].get("completion") is None


def test_return_result_settles_without_a_new_screen_and_survives_compaction():
    p = scenario()
    p.admit()
    fields = dict(external_link_returned=True, urls=[URL], opened=False,
                  execution_applied=False, click_executed=False)
    p.final(**fields)
    tx = p.game.get_action_transaction("one")
    assert tx["transaction_state"] == "settled"
    assert tx["settled_by"] == "external_link_returned"
    assert {key: tx[key] for key in fields} == fields
    record = p.game._act_transactions["one"]
    record["drain_index"] = p.game._transaction_event_total(record)
    assert p.game._compact_transaction_locked(record)
    assert {key: record[key] for key in EXTERNAL_LINK_RESULT_FIELDS} == {
        key: fields[key] for key in EXTERNAL_LINK_RESULT_FIELDS}
    text = handlers.render_tool_result_text(dict(ok=True, **fields))
    assert "External URL (not opened): " + URL in text


@pytest.mark.parametrize("change", [
    {"external_link_returned": False}, {"external_link_returned": 1}, {"urls": []},
    {"urls": "https://example.invalid"}, {"urls": [None]}, {"opened": True}, {"opened": 0},
])
def test_invalid_return_evidence_is_refused_before_storage(change):
    fields = dict(type="command_result", command="act", external_link_returned=True,
                  urls=[URL], opened=False)
    fields.update(change)
    assert shim_payload_error(fields)


@pytest.mark.parametrize('route', ['open_url', 'open', 'open_new', 'open_new_tab'])
def test_disable_during_owned_callback_keeps_url_guard(monkeypatch, route):
    import webbrowser
    p = prepare(monkeypatch)
    opener = p.ns['renpy'].open_url if route == 'open_url' else getattr(webbrowser, route)

    def callback():
        p.ns['vnf_player'].enabled = False
        opener(URL)

    with pytest.raises(p.ns['_VNFExternalLinkReturned']):
        p.ns['_vnf_run_agent_action'](callback)
    assert not p.opened
    opener(URL)
    assert p.opened == [URL]
