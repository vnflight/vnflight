"""Native executor and render receipts must not invent successful operations.

These cover the receipt boundaries using owned executor/scraper fixtures; they
do not replace the native engine acceptance runs.
"""
from types import SimpleNamespace as NS

import pytest

from test_modal_reachability import engine
from test_target_hover_activation import setup


@pytest.mark.parametrize('kind,verb', [('bar', 'adjust'), ('drag', 'drag')])
def test_plain_click_cannot_execute_a_control_requiring_a_different_operation(kind, verb):
    p = engine()
    runtime = p.ns['_vnf_runtime']
    runtime._vnf_current_interactions = [dict(id='owned-control', type=kind,
        source='input', display_label='Owned control', disabled=False)]
    result = p.ns['_vnf_cmd_act']('act', {'id': 'owned-control', 'nonce': 'plain-click'})
    assert result['success'] is False and result['reason'] == 'operation_required'
    assert verb in result['error']
    assert runtime._vnf_native_action_queue is None and not p.calls


@pytest.mark.parametrize('dismissed', [False, True])
def test_native_dismiss_completion_requires_a_true_handler_result(dismissed):
    from test_native_dismissal import environment
    consumer = environment()
    consumer.widget.veto = not dismissed
    row, = consumer.rows()
    p = engine()
    ended = []
    p.ns['renpy'].end_interaction = ended.append
    p.ns['_vnf_runtime'].native_dismiss_binding = consumer.runtime.native_dismiss_binding
    # Compose the real native publisher/authority proof with the queued executor.
    p.ns['_vnf_native_dismiss_current'] = consumer.ns['_vnf_native_dismiss_current']
    actions, _ = p.ns['_vnf_build_action_list']([], [row], [])
    published, = p.ns['_vnf_build_interactions'](actions)
    p.act(published['id'])
    receipt, = [event for event in p.p.events if event.get('nonce') == 'owned-act'
                and event.get('execution_pending') is False]
    assert len(consumer.widget.calls) == 1
    assert ended == ([True] if dismissed else [])
    assert receipt['success'] is dismissed
    if not dismissed:
        assert receipt['reason'] == 'dismissal_declined'


@pytest.mark.parametrize('available', [False, True])
def test_rendered_adjustment_uses_live_readback_or_reports_the_missing_slider(available):
    p = setup()
    p.queue()
    p.ns['_vnf_execute_native_action_once']()
    p.frame()
    p.ns['_vnf_execute_native_action_once']()
    p.frame()
    frame = p.ns['_vnf_runtime'].click_render_pending
    locator = object()
    frame.update(adjustment={'control_id': 'input:amount', 'applied_value': 60},
                 adjustment_locator=locator)
    observed = []
    def live(candidate):
        assert candidate is locator
        observed.append(True)
        return ((NS(adjustment=NS(value=55)), object(), None) if available
                else (None, None, 'owner_gone'))
    p.ns['_vnf_slider_live'] = live
    p.e.publish()
    receipt, = [event for event in p.e.p.events if event.get('click_completed_nonce') == 'target-hover']
    readback = receipt['adjustment_readback']
    assert observed == [True] and readback['control_id'] == 'input:amount'
    if available:
        assert readback == dict(control_id='input:amount', readback_status='observed', observed_value=55)
    else:
        assert readback == dict(control_id='input:amount', readback_status='unavailable',
                               readback_reason='slider_no_longer_available')
    assert p.ns['_vnf_runtime'].click_render_pending is None
