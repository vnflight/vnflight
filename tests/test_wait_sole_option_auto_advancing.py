"""A sole option the shim takes after its reading delay is not a decision.

That menu publishes no request: a wait sees only the game's own controls
(Roadwarden's navigation bar) and used to hand them back as the decision
while the shim was still about to take the option.
"""
import inspect
import sys
import time

import pytest

from test_bridge_http import provisioned_bridge, _assign_slot


NAVIGATION = {'type': 'screen_content', 'screens': ['navigation'], 'texts': [],
              'buttons': [{'label': 'Inventory', 'actions': ['Show'], 'index': 1},
                          {'label': 'Journal', 'actions': ['Show'], 'index': 2}]}


@pytest.mark.parametrize('auto_advancing', [False, True])
def test_a_wait_keeps_waiting_while_the_sole_option_is_auto_advancing(
        provisioned_bridge, auto_advancing, simulated_host_time):
    fx = provisioned_bridge
    slot = _assign_slot(fx)
    base = '/' + str(slot)
    assert fx.post(base + '/event', NAVIGATION)[0] == 200
    assert fx.post(base + '/event', {'type': 'game_state',
                                     '_auto_advancing': auto_advancing})[0] == 200
    assert fx.post(base + '/event', {'type': 'narration', 'text': 'The road bends.'})[0] == 200
    assert fx.post(base + '/event', {'type': 'auto_skipped', 'label': 'I ride on.'})[0] == 200
    client = fx.clients[slot]
    poll = client.poll

    def stepped_poll(timeout=5.0, **kwargs):
        events = poll(timeout=0, **kwargs)
        if not events:
            simulated_host_time.sleep(min(timeout, .1))
        return events

    client.poll = stepped_poll
    started = simulated_host_time.monotonic()
    waited = client.wait(timeout=3.0)
    elapsed = simulated_host_time.monotonic() - started
    if auto_advancing:
        # Held to the deadline: the navigation bar is not the decision.
        assert waited.stop_reason != 'decision'
        assert elapsed >= 2.5
    else:
        assert waited.stop_reason == 'decision'
        assert elapsed < 2.5


def test_the_flag_counts_only_without_a_published_request():
    from vnflight.client import _sole_option_auto_advancing
    flagged = dict(game_state=dict(_auto_advancing=True, _auto_advancing_request_id=None))
    assert _sole_option_auto_advancing(flagged)
    # A published request carries its own flag through the pending path.
    assert not _sole_option_auto_advancing(dict(flagged, pending_request=dict(id='r1')))
    assert not _sole_option_auto_advancing(dict(game_state=dict(
        _auto_advancing=True, _auto_advancing_request_id='r1')))
    assert not _sole_option_auto_advancing(dict(game_state=dict(_auto_advancing=False)))


def test_an_act_does_not_settle_on_the_controls_beside_a_sole_option():
    """The act settle reads the same flag: without a request, the game's
    own controls beside a sole option are not the act's outcome."""
    from vnflight import handlers
    from vnflight.format import build_state_data
    raw = dict(status='waiting', screen=dict(NAVIGATION, buttons=NAVIGATION['buttons']),
               game_state=dict(_auto_advancing=True, _auto_advancing_request_id=None))
    data = build_state_data(raw)
    assert data.get('_sole_option_auto_advancing') is True
    assert handlers._pending_auto_advancing({'_data': data})
    data = build_state_data(dict(raw, game_state=dict(_auto_advancing=False)))
    assert '_sole_option_auto_advancing' not in data
    assert not handlers._pending_auto_advancing({'_data': data})


def test_the_public_wait_reply_keeps_the_flag_for_the_act_settle(provisioned_bridge):
    """The wait reply merges a fresh decision sample; the flag is part of it."""
    from vnflight import handlers
    fx = provisioned_bridge
    slot = _assign_slot(fx)
    topics = dict(NAVIGATION, buttons=[dict(row, category='topics') for row in NAVIGATION['buttons']])
    for event in (topics, dict(type='game_state', _auto_advancing=True)):
        assert fx.post('/' + str(slot) + '/event', event)[0] == 200
    reply = handlers.handle_tool(handlers.HandlerContext(fx.clients[slot]), 'wait', {'timeout': 1})
    assert handlers._pending_auto_advancing(reply)


def test_a_changed_panel_beside_an_automatic_option_does_not_end_the_act():
    """Controls beside a sole option the game is taking are not a decision."""
    from vnflight.act_settle import (_ActSettleEvidence, _act_settle_awaits_outcome,
                                     _act_settle_positive_verdict)
    evidence = _ActSettleEvidence(bridge_settled=True, decision=True, surface_changed=True,
                                  auto_advancing=True)
    assert _act_settle_awaits_outcome(evidence)
    assert _act_settle_positive_verdict(evidence) is None
    # A terminal still ends it.
    evidence.terminal = True
    assert not _act_settle_awaits_outcome(evidence)


@pytest.mark.parametrize('story_unread', [False, True])
def test_a_menu_in_the_last_snapshot_is_returned_at_the_deadline(provisioned_bridge, monkeypatch,
                                                                  story_unread):
    """Returned only when no story before it is unread: a choice shown ahead
    of the line that explains it reads out of order."""
    fx = provisioned_bridge
    slot = _assign_slot(fx)
    client = fx.clients[slot]
    assert fx.post('/' + str(slot) + '/event', NAVIGATION)[0] == 200
    assert fx.post('/' + str(slot) + '/event', {'type': 'narration', 'text': 'The road bends.'})[0] == 200
    original_get = client._get
    clock = [0.0]

    def get(path, *args, **kwargs):
        reply = original_get(path, *args, **kwargs)
        # Only wait's own idle snapshot (not the pending check's read).
        if (path == '/state' and sys._getframe(1).f_code is inspect.unwrap(type(client).wait).__code__
                and isinstance(reply[1], dict) and not clock[0]):
            # The menu arrives with the snapshot, and the call runs out.
            reply[1]['pending_request'] = dict(type='choice_request', id='late-menu',
                                               choices=[dict(index=1, label='Turn left')],
                                               # Unread: a line sits between the reader and it.
                                               _seq=(client.cursor or 0) + (3 if story_unread else 1))
            clock[0] = 1e9
        return reply

    client._get = get
    real = time.monotonic
    monkeypatch.setattr('vnflight.client.time.monotonic', lambda: real() + clock[0])
    poll = client.poll
    client.poll = lambda timeout=5.0, **kwargs: poll(timeout=min(timeout, .1), **kwargs)
    waited = client.wait(timeout=5.0)
    if story_unread:
        assert waited.stop_reason == 'deadline' and waited.pending is None
    else:
        assert waited.stop_reason == 'decision'
        assert (waited.pending or {}).get('id') == 'late-menu'
