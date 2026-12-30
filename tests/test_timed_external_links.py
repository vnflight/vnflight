"""Agent-released native timers retain the launch-only external URL policy."""
from types import SimpleNamespace as NS

import pytest

from test_external_link_policy import prepare, URL
from test_shim_static import exec_shim_nodes, shim_nodes
from test_timed_choices import ENGINES, decision_timer
from vnflight.format import build_wait_data, format_wait_text
from vnflight.shim_schema import shim_payload_error


def released_timer(monkeypatch, engine, *, mode='hold', policy='return'):
    q = decision_timer(engine, mode=mode)
    p = prepare(monkeypatch, engine)
    # Keep the exact SDK timer; use the browser fixture's SDK action runner
    # and genuine installed URL guard, both sharing this timer's runtime.
    p.ns['_vnf_runtime'] = q.runtime
    p.ns['vnf_player'] = q.player
    q.player.external_links = policy
    q.ns['_vnf_run_agent_action'] = p.ns['_vnf_run_agent_action']
    q.ns['_VNFExternalLinkReturned'] = p.ns['_VNFExternalLinkReturned']
    return q, p


@pytest.mark.parametrize('engine', ENGINES)
@pytest.mark.parametrize('policy', ['return', 'open'])
@pytest.mark.parametrize('shape', ['native', 'list', 'swallowed', 'error', 'terminal'])
def test_released_native_timer_returns_url_and_preserves_schedule_and_actual_effects(monkeypatch, engine, policy, shape):
    q, p = released_timer(monkeypatch, engine, policy=policy)
    action = p.open_url(URL)
    if shape == 'list':
        actions = [p.sdk.Function(lambda: p.effects.append('before')), action,
                   p.sdk.Function(lambda: p.effects.append('after'))]
        q.p.timer.function = lambda: p.ns['renpy'].run(actions)
    elif shape in ('swallowed', 'error', 'terminal'):
        def callback():
            p.effects.append('before')
            try:
                action()
            except Exception:
                p.effects.append('caught')
            if shape == 'error':
                raise ValueError('owned timer callback error')
            return 'native return' if shape == 'terminal' else None
        q.p.timer.function = callback
    else:
        q.p.timer.function = action
    q.render(0)
    q.tick(20)
    q.ns['_vnf_timed_rows']()[0]['_action_obj']()
    q.tick(20)
    q.tick(22.9)
    assert not p.effects and not p.opened and not q.events
    if shape == 'error':
        with pytest.raises(ValueError, match='owned timer callback error'):
            q.tick(23)
    else:
        result = q.tick(23)
        if shape == 'terminal': assert result == 'native return'
    assert q.p.timer.state.next_event is None
    assert p.opened == ([URL] if policy == 'open' else [])
    notices = [row for row in q.events if row['type'] == 'notification']
    if policy == 'return':
        notice, = notices
        assert notice['urls'] == [URL] and notice['opened'] is False
        assert notice['outcome_unconfirmed'] and shim_payload_error(notice) is None
        public = format_wait_text(build_wait_data(q.events), fmt='json')
        assert URL in str(public) and 'not opened' in str(public)
        if shape == 'list': assert p.effects == ['before']
    else:
        assert not notices
        if shape == 'list': assert p.effects == ['before', 'after']
    q.tick(100)
    assert len([row for row in q.events if row['type'] == 'notification']) == len(notices)
    assert q.runtime.agent_action_depth == 0
    action()  # Later human input remains native.
    assert p.opened[-1] == URL and not q.faults


@pytest.mark.parametrize('engine', ENGINES)
def test_unreleased_real_time_timer_keeps_native_url_behavior(monkeypatch, engine):
    q, p = released_timer(monkeypatch, engine, mode='real_time')
    q.p.timer.function = p.open_url(URL)
    q.render(0)
    q.tick(0)
    q.tick(3)
    assert p.opened == [URL] and not q.events and not q.faults


@pytest.mark.parametrize('engine', ENGINES)
def test_released_timer_hides_url_even_if_callback_removes_masked_input(monkeypatch, engine):
    q, p = released_timer(monkeypatch, engine)
    q.ns['_vnf_request'] = NS(input_delivery={'masked': True})

    def callback():
        q.ns['_vnf_request'].input_delivery = None
        p.ns['renpy'].open_url(URL)

    q.p.timer.function = callback
    q.render(0)
    q.tick(20)
    q.ns['_vnf_timed_rows']()[0]['_action_obj']()
    q.tick(20)
    q.tick(23)
    notice, = [e for e in q.events if e['type'] == 'notification']
    assert notice['urls'] == ['[masked]']
    assert URL not in str(q.events) and not p.opened
