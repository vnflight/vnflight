"""A declared surface whose text comes a moment later is held for that text.

Some games draw a decision's controls in one interaction and the question
that belongs to them in the next (Long Live the Queen's weekend map: the
activities at t, the question about 1.5 s later as transient text). An act
or wait that returned on the controls showed the menu without its question.
An adapter declares such a surface with _vnf_expect_text_after(target,
seconds); the shim marks the game_state with the hold while the interaction
shows no text, and act/wait read on until the text (or any new story row)
arrives, for at most the hold. Undeclared surfaces are unchanged.
"""
from vnflight import act_settle_handlers as _act_settle_handlers
import re
import threading
import time
from types import SimpleNamespace as NS

import pytest

from test_shim_static import SHIM, load_shim_functions
from test_bridge_http import provisioned_bridge, _assign_slot  # noqa: F401
from scripted_game import call, game, install_virtual_host_clock, running_bridge, virtual_clock, virtual_game  # noqa: F401
from vnflight import handlers
from vnflight.act_settle import (
    TEXT_FOLLOWS_MAX_SECONDS, _ActSettleEvidence, _act_settle_verdict, text_follows_marker,
    text_follows_release, text_follows_remaining)


def shim_max_seconds():
    found = re.search(r"(?m)^\s*_VNF_TEXT_FOLLOWS_MAX_SECONDS = ([0-9.]+)\s*$",
                      SHIM.read_text(encoding="utf-8"))
    return float(found.group(1))


def declarations(presented_say=None):
    ns = load_shim_functions('_vnf_expect_text_after', '_vnf_text_follows_seconds',
                             '_vnf_adapter_registration', '_vnf_validate_adapter_name',
                             '_vnf_note_adapter_failure', namespace=dict(
                                 _vnf_text_follows_rules=[], _VNF_TEXT_FOLLOWS_MAX_SECONDS=shim_max_seconds(),
                                 _vnf_runtime=NS(), _vnf_log=lambda message: None,
                                 _vnf_dump_log_ring=lambda reason: None, _VNF_CONTROL_EXCEPTIONS=()))
    # The live dialogue line, if any (the fixture loader supplies its own).
    ns['_vnf_presented_say'] = lambda: presented_say
    return ns


ROWS = [dict(id='map:Garden', label='Garden', screen='weekend_map', source='button',
             action_strs=['Partial value=garden']),
        dict(id='map:Mood', label='Mood', screen='weekend_map', source='button')]


def test_the_shim_and_the_client_share_one_bound():
    assert shim_max_seconds() == TEXT_FOLLOWS_MAX_SECONDS == 5.0


def test_a_declared_screen_is_held_and_an_undeclared_one_is_not():
    ns = declarations()
    assert ns['_vnf_text_follows_seconds'](ROWS, {}) is None  # nothing declared
    assert ns['_vnf_expect_text_after']('other_screen', 2) is True
    assert ns['_vnf_text_follows_seconds'](ROWS, {}) is None
    assert ns['_vnf_expect_text_after']('weekend_map', 3) is True
    assert ns['_vnf_text_follows_seconds'](ROWS, {}) == 3.0


def test_a_predicate_sees_copies_of_the_rows():
    ns = declarations()
    seen = []
    def weekend(rows):
        seen.append(rows)
        rows[0]['label'] = 'changed'
        return any('Partial value=garden' in row.get('action_strs', ()) for row in rows)
    assert ns['_vnf_expect_text_after'](weekend, 2.5) is True
    assert ns['_vnf_text_follows_seconds'](ROWS, {}) == 2.5
    assert ROWS[0]['label'] == 'Garden'
    assert ns['_vnf_text_follows_seconds'](ROWS[1:], {}) is None
    # Only True matches: a truthy non-boolean is not a declaration.
    ns = declarations()
    ns['_vnf_expect_text_after'](lambda rows: 'yes', 2)
    assert ns['_vnf_text_follows_seconds'](ROWS, {}) is None


def test_the_hold_ends_once_the_interaction_shows_text():
    ns = declarations()
    ns['_vnf_expect_text_after']('weekend_map', 3)
    assert ns['_vnf_text_follows_seconds'](ROWS, {'_transient': []}) == 3.0
    assert ns['_vnf_text_follows_seconds'](ROWS, {'_transient': ['What will you do?']}) is None
    ns = declarations(presented_say={'widget': None})
    ns['_vnf_expect_text_after']('weekend_map', 3)
    assert ns['_vnf_text_follows_seconds'](ROWS, {}) is None


def test_a_failing_predicate_is_contained_and_holds_nothing():
    ns = declarations()
    def broken(rows):
        raise KeyError('owned')
    ns['_vnf_expect_text_after'](broken, 2)
    assert ns['_vnf_text_follows_seconds'](ROWS, {}) is None
    failures = list(ns['_vnf_runtime'].adapter_hook_failures.values())
    assert failures == [dict(hook='text_follows', callback='broken', reason='KeyError')]


@pytest.mark.parametrize('seconds', [0, -1, 5.01, 60, float('nan'), True, '3', None])
def test_the_hold_is_bounded(seconds):
    ns = declarations()
    assert ns['_vnf_expect_text_after']('weekend_map', seconds) is False
    assert ns['_vnf_text_follows_rules'] == []
    assert ns['_vnf_expect_text_after']('weekend_map', 5) is True


def test_the_published_game_state_carries_the_hold():
    """The real publication path: game_state marks a declared surface only."""
    from test_autoskip_handover import pipeline
    p = pipeline()
    p.ns['_vnf_presented_say'] = lambda: None
    data = p.render()
    published = [e for e in p.events if e.get('type') == 'game_state']
    assert '_text_follows' not in published[-1] and '_text_follows' not in data
    p.ns['_vnf_text_follows_rules'].append(('nvl', 3.0))
    data = p.render()
    published = [e for e in p.events if e.get('type') == 'game_state']
    assert published[-1]['_text_follows'] == 3.0
    assert data['_text_follows']['seconds'] == 3.0


# -- the client's wait ------------------------------------------------------

BUTTONS = {'type': 'screen_content', 'screens': ['weekend_map'], 'texts': [],
           'buttons': [{'label': 'Garden', 'actions': ['Partial'], 'index': 1},
                       {'label': 'Court', 'actions': ['Partial'], 'index': 2}]}


def surface(fx, hold, serial=7):
    slot = _assign_slot(fx)
    base = '/' + str(slot)
    assert fx.post(base + '/event', {'type': 'narration', 'text': 'Now the weekend.'})[0] == 200
    assert fx.post(base + '/event', BUTTONS)[0] == 200
    state = {'type': 'game_state', 'interaction_serial': serial}
    if hold is not None:
        state['_text_follows'] = hold
    assert fx.post(base + '/event', state)[0] == 200
    client = fx.clients[slot]
    poll = client.poll
    client.poll = lambda timeout=5.0, **kwargs: poll(timeout=min(timeout, .1), **kwargs)
    return base, client


def timed_wait(client, clock, timeout=8.0):
    started = clock.monotonic()
    waited = client.wait(timeout=timeout)
    return waited, clock.monotonic() - started


def test_an_undeclared_surface_returns_at_once(provisioned_bridge, monkeypatch):
    clock = install_virtual_host_clock(monkeypatch, server=getattr(provisioned_bridge, "server", None))
    _, client = surface(provisioned_bridge, None)
    waited, elapsed = timed_wait(client, clock)
    assert waited.stop_reason == 'decision'
    assert elapsed < 3.0


def test_a_declared_surface_is_held_up_to_its_bound(provisioned_bridge, monkeypatch):
    clock = install_virtual_host_clock(monkeypatch, server=getattr(provisioned_bridge, "server", None))
    _, client = surface(provisioned_bridge, 4.0)
    waited, elapsed = timed_wait(client, clock)
    assert waited.stop_reason == 'decision'
    assert 3.9 <= elapsed < 6.0
    # Held once: the client remembers the surface, so a later act or wait
    # on it is not held again.
    assert client.text_follows_hold(client._last_poll_game_state) == 0.0


def test_the_hold_ends_when_the_text_arrives(provisioned_bridge, monkeypatch):
    clock = install_virtual_host_clock(monkeypatch, server=getattr(provisioned_bridge, "server", None))
    fx = provisioned_bridge
    base, client = surface(fx, 5.0)
    def question():
        fx.post(base + '/event', {'type': 'screen_text', 'texts': ['What will you do this weekend?'],
                                  'screens': ['_transient']})
        fx.post(base + '/event', {'type': 'game_state', 'interaction_serial': 8,
                                  'modal_texts_by_screen': {'_transient': ['What will you do this weekend?']},
                                  'awaited_screens': ['_transient']})
    clock.after(0.5, question)
    waited, elapsed = timed_wait(client, clock)
    assert waited.stop_reason == 'decision'
    assert elapsed < 4.0  # the 5 s hold ended with the text
    assert any(e.get('type') == 'screen_text' for e in waited.events)


def test_a_story_row_after_the_marked_state_releases_the_hold():
    class Client:
        text_follows_hold = __import__('vnflight.client', fromlist=['BridgeClient']).BridgeClient.text_follows_hold
    client = Client()
    state = {'_text_follows': 4, 'interaction_serial': 3, '_shim_instance': 'owned', '_seq': 10}
    assert client.text_follows_hold(state, [{'type': 'narration', '_seq': 9}], now=100.0) == 4.0
    assert client.text_follows_hold(state, [{'type': 'narration', '_seq': 11}], now=100.5) == 0.0
    assert client.text_follows_hold(state, [], now=100.6) == 0.0


# -- the act settle ---------------------------------------------------------

def test_the_one_settle_policy_reads_on_while_the_text_follows():
    held = _ActSettleEvidence(bridge_settled=True, decision=True, surface_changed=True,
                              post_action_sample=True, action_applied=True, pending_surface=True,
                              text_follows=True)
    assert _act_settle_verdict(held) == 'continue'
    held.text_follows = False
    assert _act_settle_verdict(held) == 'done'
    ended = _ActSettleEvidence(bridge_settled=True, terminal=True, text_follows=True)
    assert _act_settle_verdict(ended) == 'done'


def test_an_act_on_a_declared_surface_continues_until_its_bound():
    class Client:
        pass
    ctx = NS(client=Client())
    observer = handlers._ActSettleObserver(ctx, pre_surface_sig=None, story_entry=False,
                                           rescrape_expected=False)
    observer.note_transaction({'transaction_state': 'settled', 'action_nonce': 'n'})
    marker = text_follows_marker({'_text_follows': 3, 'interaction_serial': 4, '_shim_instance': 'owned'})
    pending = {'id': 'weekend', 'type': 'choice_request', 'choices': [{'label': 'Garden'}]}
    rendered = {'pending': pending, '_data': {'pending': pending, '_text_follows': marker}}
    assert observer.judge(rendered, now=50.0) == 'continue'
    assert observer.judge(rendered, now=52.9) == 'continue'
    assert observer.judge(rendered, now=53.1) == 'done'
    # Without the mark the same surface is the act's outcome at once.
    fresh = handlers._ActSettleObserver(NS(client=Client()), pre_surface_sig=None,
                                        story_entry=False, rescrape_expected=False)
    fresh.note_transaction({'transaction_state': 'settled', 'action_nonce': 'n'})
    assert fresh.judge({'pending': pending, '_data': {'pending': pending}}, now=50.0) == 'done'


def test_the_marker_is_validated_and_capped():
    assert text_follows_marker({'_text_follows': True}) is None
    assert text_follows_marker({'_text_follows': float('nan')}) is None
    assert text_follows_marker({'_text_follows': 0}) is None
    assert text_follows_marker({'_text_follows': 60})['seconds'] == TEXT_FOLLOWS_MAX_SECONDS
    marker = text_follows_marker({'_text_follows': 2, 'interaction_serial': 1})
    seen = {}
    assert text_follows_remaining(marker, seen, 10.0) == 2.0
    text_follows_release(marker, seen)
    assert text_follows_remaining(marker, seen, 10.1) == 0.0


# -- the hold across a shown decision, a CLI checkpoint, predicate copies ----

def test_a_predicate_cannot_change_a_published_rows_nested_lists():
    ns = declarations()
    rows = [dict(ROWS[0], action_strs=['Partial value=garden'])]
    def predicate(copied):
        copied[0]['action_strs'].pop()
        return False
    assert ns['_vnf_expect_text_after'](predicate, 3)
    assert ns['_vnf_text_follows_seconds'](rows, {}) is None
    assert rows[0]['action_strs'] == ['Partial value=garden']


def test_an_expired_surface_stays_released_in_the_next_cli_call(tmp_path, monkeypatch):
    from vnflight import cli
    from vnflight.lib import ClientState
    from test_cli_wait_and_history import _boundary_client
    args = cli.build_parser().parse_args(['state'])
    store = ClientState(str(tmp_path))
    state = dict(_text_follows=3.0, _shim_instance='fixture-instance', interaction_serial=7, _seq=10)
    first = _boundary_client()
    first.state()
    assert first.text_follows_hold(state, now=100) == 3.0
    assert first.text_follows_hold(state, now=104) == 0.0
    other = dict(state, interaction_serial=8)
    assert first.text_follows_hold(other, now=104) == 3.0  # still running at the save
    cli._save_session(first, args, store, strict=True)
    restored = _boundary_client()
    monkeypatch.setattr(cli, '_select_cli_session', lambda *_: restored)
    second = cli._make_session(args, ClientState(str(tmp_path)))
    assert second.text_follows_hold(state, now=105) == 0.0
    assert 0.0 < second.text_follows_hold(other, now=105) <= 2.0 + 0.5


@pytest.mark.parametrize('show_first', [False, True])
def test_a_wait_after_state_on_a_declared_choice_receives_its_question(virtual_game, show_first):  # noqa: F811
    g = virtual_game('surface-review')
    frame = g.frame
    g.frame = lambda *a, **k: frame(*a, _text_follows=3.0, **k)
    g.menu('m1', ['East', 'West'])
    if show_first:
        _, first, _ = call(g.ctx, 'state')
        assert 'East' in first, first
    question = 'Which road do you take?'
    g.after(2.2, lambda: g.ev('narration', text=question))
    _, text, elapsed = call(g.ctx, 'wait', {'timeout': 5})
    assert question in text, (elapsed, text)


def _surface(serial):
    return {'_text_follows': 3, '_shim_instance': 'fixture', 'interaction_serial': serial, '_seq': 10}


def test_a_clock_change_between_cli_calls_does_not_revive_an_expired_hold(monkeypatch):
    from vnflight import client as client_module
    from vnflight.client import BridgeClient
    clock = NS(mono=100.0, wall=10000.0)
    monkeypatch.setattr(client_module, 'time', NS(monotonic=lambda: clock.mono, time=lambda: clock.wall))
    before = BridgeClient()
    assert before.text_follows_hold(_surface(1)) == 3.0
    assert before.text_follows_hold(_surface(2)) == 3.0
    clock.mono += 4
    clock.wall += 4
    assert before.text_follows_hold(_surface(1)) == 0.0  # observed expired
    checkpoint = before.text_follows_checkpoint()
    clock.mono += 1
    clock.wall -= 60                                      # the wall clock went back
    after = BridgeClient()
    after.restore_text_follows(checkpoint + [['fixture', 9, float('inf')], ['fixture', 8, float('nan')]])
    # A start time now in the future is not evidence; neither is a non-finite one.
    assert set(after._text_follows_seen) == {('fixture', 1)}
    assert after.text_follows_hold(_surface(1)) == 0.0


def test_released_surfaces_respect_the_size_bound():
    from vnflight.client import BridgeClient
    client = BridgeClient()
    for serial in range(100):
        assert client.text_follows_hold(_surface(serial), [{'type': 'narration', '_seq': 11}]) == 0.0
    assert len(client.text_follows_checkpoint()) <= 32
    restored = BridgeClient()
    restored.restore_text_follows([['fixture', n, None] for n in range(100)])
    assert len(restored._text_follows_seen) <= 32


def test_state_explains_only_an_active_surface_hold(virtual_game):
    g = virtual_game("surface-note")
    frame = g.frame
    g.frame = lambda *a, **k: frame(*a, _text_follows=5.0, **k)
    g.menu("m1", ["East", "West"])
    _, text, _ = call(g.ctx, "state")
    assert "East" in text and "text is still arriving" in text and "wait()" in text
    g.ctx.client.text_follows_hold(g.ctx.client.state()["game_state"],
                                   [{"type": "narration", "_seq": 999}])
    _, text, _ = call(g.ctx, "state")
    assert "East" in text and "text is still arriving" not in text


def test_screen_button_waits_for_the_declared_question(monkeypatch, simulated_host_time):
    ctx = NS(client=NS())
    marker = text_follows_marker({"_text_follows": 5, "interaction_serial": 1})
    marked = {"buttons": "Garden", "_data": {"_text_follows": marker}}
    arrived = {"buttons": "Garden", "text": "Where will you go?", "_data": {}}
    frames = iter([marked, marked, arrived])
    monkeypatch.setattr(_act_settle_handlers, "handle_state", lambda *args: next(frames, arrived))
    monkeypatch.setattr(_act_settle_handlers, "_act_interrupt_requested", lambda ctx: False)
    out = handlers._wait_for_rendered_state_change(ctx, (), {}, timeout=3, settle_delay=0)
    assert out == arrived


def test_declared_screen_text_can_arrive_without_another_frame(virtual_game):
    from test_load_screen_decision_wait import ROWS, BUTTONS, SCREEN

    g = virtual_game("screen-text")
    row = dict(id="panel:Hide", index=1, source="button", type="nav", screen="panel",
               display_label="Close", action_names=["Hide"], action_strs=["Hide screen=panel"])
    button = dict(id=row["id"], index=1, screen="panel", label="Close", actions=["Hide"],
                  action_strs=row["action_strs"])
    g.ev("screen_content", buttons=[button], interactions=[row], screens=["panel"])
    g.frame([row], [button], new=True, awaited_screens=["panel"])
    assert "Close" in call(g.ctx, "state")[1]

    def act(g, command):
        for pending in (True, False):
            g.ev("command_result", command="act", nonce=command["nonce"], success=True,
                 execution_pending=pending, resolved_as="button", interaction_type="nav",
                 label="Close", action_names=["Hide"], click_executed=not pending)
        g.ev("screen_content", **SCREEN)
        g.frame(ROWS, BUTTONS, new=True, awaited_screens=["terminal_choice"], _text_follows=5.0)
        g.ev("narration", text="Which way?")

    g.script["act"] = act
    _, text, _ = call(g.ctx, "act", {"target": "Close", "result_timeout": 3})
    assert "Which way?" in text and "Toolkit" in text, text
