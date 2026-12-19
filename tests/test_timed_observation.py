"""A public response grants time once, to exactly the decision it delivered."""
from types import SimpleNamespace as NS

import pytest

from test_timed_choices import ENGINES, decision_timer
from test_input_retirement_http import bridge
from test_command_eviction_http import CounterPeer
from vnflight import handlers as H, presented_table
from vnflight.action_outcome import ACTION_SUBMISSION, ActionSubmission


@pytest.mark.parametrize('engine', ENGINES)
def test_delivery_starts_the_full_delay_once_on_each_native_timer(engine):
    q = decision_timer(engine, mode='real_time')
    q.render(0)
    q.tick(0)
    q.player.timer_start = 'observed'
    q.tick(1)  # Two seconds remained before the hold began.
    q.tick(20)
    meta = q.ns['_vnf_timed_metadata']()
    assert meta['held'] and meta['remaining'] == 2 and not meta['observed']
    assert q.ns['_vnf_timed_rows']() == []  # No immediately stale release row.
    args = dict(timer_id=meta['id'])
    ack = q.ns['_vnf_cmd_timed_observed']('timed_observed', args)
    assert ack == dict(success=True, timer_observed=meta['id'])
    q.tick(25)
    q.tick(27)
    assert not q.p.fired
    assert q.ns['_vnf_cmd_timed_observed']('timed_observed', args) == ack
    q.tick(28)
    assert q.p.fired == ['native action'] and not q.faults


@pytest.mark.parametrize('change', ['context', 'timeline', 'id', 'mode', 'start', 'finished'])
def test_stale_delivery_never_releases_another_countdown(change):
    q = decision_timer('8.5.2', mode='real_time')
    q.player.timer_start = 'observed'
    q.render(0)
    q.tick(10)
    old = q.ns['_vnf_timed_scope']()
    args = dict(timer_id=old['id'])
    if change == 'context': q.p.renpy.game.context = lambda: object()
    if change == 'timeline': q.runtime.timeline_serial += 1
    if change == 'id': args['timer_id'] = 'another-decision'
    if change == 'mode': q.player.timed_choices = 'hold'
    if change == 'start': q.player.timer_start = 'shown'
    if change == 'finished': old['finished'] = True
    result = q.ns['_vnf_cmd_timed_observed']('timed_observed', args)
    assert result == dict(success=False, reason='timed_decision_changed', execution_applied=False,
                          error='The timed decision changed before its countdown started.')
    assert not old['observed'] and not q.p.fired


def test_game_rescheduling_wins_over_full_delay_grant():
    q = decision_timer('7.5.2', mode='real_time')
    q.player.timer_start = 'observed'
    q.render(0)
    q.tick(10)
    meta = q.ns['_vnf_timed_metadata']()
    q.p.timer.state.next_event = 100  # A native write while the response travels.
    assert q.ns['_vnf_cmd_timed_observed']('timed_observed', dict(timer_id=meta['id']))['success']
    q.tick(20)
    q.tick(99)
    assert not q.p.fired
    q.tick(100)
    assert q.p.fired


def metadata():
    return dict(id='owned-decision', mode='real_time', start='observed', held=True,
                observed=False, remaining=3, timer_count=1, countdown=False)


@pytest.mark.parametrize('submitted', [False, True])
def test_internal_renders_do_not_acknowledge_until_final_public_delivery(monkeypatch, submitted):
    from vnflight.format import format_state_text
    calls = []
    def observe(timed):
        calls.append(timed)
        return submitted
    client = NS(bridge_url='http://127.0.0.1:1', slot_prefix='/1', observe_timed_choice=observe)
    ctx = H.HandlerContext(client=client)
    def state(ctx, params):
        internal = format_state_text(dict(timed_choice=metadata()), fmt='json')
        presented_table.publish_binding(ctx, None, internal)
        assert not calls
        return internal
    monkeypatch.setitem(H._HANDLERS, 'state', state)
    result = H.handle_tool(ctx, 'state', {})
    assert calls == [metadata()]
    assert result['timed_choice']['observation_submitted'] is submitted
    text = H.render_tool_result_text(result)
    assert ('countdown starts' in text) is submitted
    assert ('unconfirmed' in text) is not submitted


@pytest.mark.parametrize('variant', ['hold', 'shown', 'observed', 'no_metadata'])
def test_other_responses_never_acknowledge_a_timer(variant):
    timed = metadata()
    if variant == 'hold': timed['mode'] = 'hold'
    if variant == 'shown': timed['start'] = 'shown'
    if variant == 'observed': timed.update(observed=True, held=False)
    calls = []
    result = dict(timed_choice=timed) if variant != 'no_metadata' else {}
    presented_table.publish_binding(NS(client=NS(observe_timed_choice=calls.append)), None, result)
    assert not calls


def timer_peer(bridge):
    peer = CounterPeer(bridge)
    q = decision_timer('8.5.2', mode='real_time')
    q.player.timer_start = 'observed'
    q.render(0)
    q.tick(10)
    meta = q.ns['_vnf_timed_metadata']()
    # The HTTP dispatcher and the SDK timer live in separate test runtimes.
    # In the game the dispatcher sees the frame that published the timer.
    peer.namespace['_vnf_runtime'].key_event_frame = q.runtime.key_event_frame
    peer.state.push_event(dict(type='game_state', timed_choice=meta))
    peer.namespace['_vnf_add_command_handler']('timed_observed', q.ns['_vnf_cmd_timed_observed'])
    return peer, q, meta


@pytest.mark.parametrize('fault', ['none', 'lost_post_reply', 'failed_checkpoint'])
def test_real_http_acknowledgment_keeps_identity_and_outer_act_evidence(bridge, monkeypatch, fault):
    peer, q, meta = timer_peer(bridge)
    posted, checkpoints = [], []
    original = peer.client._post
    def post(path, body, **kwargs):
        answer = original(path, body, **kwargs)
        posted.append((path, dict(body)))
        if fault == 'lost_post_reply' and len(posted) == 1:
            return 0, dict(error='owned lost response')
        return answer
    def checkpoint():
        checkpoints.append(dict(peer.client._uncertain_command_submissions))
        if fault == 'failed_checkpoint': raise OSError('owned checkpoint failure')
    monkeypatch.setattr(peer.client, '_post', post)
    monkeypatch.setattr(peer.client, '_continuation_writer', checkpoint, raising=False)
    outer = ActionSubmission(command=dict(name='act', nonce='already-applied'), result=dict(success=True))
    token = ACTION_SUBMISSION.set(outer)
    try:
        accepted = peer.client.observe_timed_choice(meta)
        assert accepted is (fault == 'none')
        assert outer.command == dict(name='act', nonce='already-applied')
        assert outer.result == dict(success=True) and outer.response is None
        assert ACTION_SUBMISSION.get() is outer
    finally:
        ACTION_SUBMISSION.reset(token)
    assert len(checkpoints) == 1 and len(checkpoints[0]) == 1
    if fault == 'failed_checkpoint':
        assert not posted and peer.state.pending_command is None
        assert q.ns['_vnf_timed_metadata']()['held']
        return
    if fault == 'lost_post_reply':
        assert peer.client.observe_timed_choice(meta)
        assert posted[-1][0] == '/command-result'
        assert posted[0][1] == posted[-1][1]  # Resume the same frozen command.
    command = peer.state.pending_command
    assert command['name'] == 'timed_observed'
    assert peer.dispatch()
    assert not q.ns['_vnf_timed_metadata']()['held']
    assert not peer.dispatch()


def test_response_for_an_old_timer_does_not_submit_into_a_new_one(bridge, monkeypatch):
    peer, q, meta = timer_peer(bridge)
    old = dict(meta, id='old-timer')
    monkeypatch.setattr(peer.client, '_post', lambda *a, **k: pytest.fail('old delivery submitted'))
    assert not peer.client.observe_timed_choice(old)
    assert peer.state.pending_command is None
    assert q.ns['_vnf_timed_metadata']()['held']
