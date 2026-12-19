"""A completed click needs its own rendered successor, not a hover frame."""
import pytest

from test_settlement_truth import fake_clock
from test_target_activation_settlement import scenario
from test_target_hover_activation import setup, RECORDS


@pytest.mark.parametrize('revision', [3, 4])
def test_preclick_frame_never_settles_but_owned_postclick_frame_does(monkeypatch, revision):
    now = fake_clock(monkeypatch)
    p = scenario(); p.admit(); p.marker(); p.screen(revision)
    final = p.final(click_render_pending=True)
    now[0] += 2
    assert p.game.get_action_transaction('one')['transaction_state'] == 'applied'
    frame = p.screen(revision, click_completed_nonce='one')
    assert frame['_source_seq'] > final['_source_seq']
    now[0] += 2
    tx = p.game.get_action_transaction('one')
    assert tx['transaction_state'] == 'settled'
    assert tx['settled_by'] == 'click_render_completed'
    assert tx['settled_screen']['_source_seq'] == frame['_source_seq']


def test_late_never_seen_preclick_frame_cannot_settle_by_arrival_order(monkeypatch):
    now = fake_clock(monkeypatch); p = scenario(); p.admit()
    p.final(click_render_pending=True, _source_seq=10)
    p.screen(4, _source_seq=9, click_completed_nonce='one')
    now[0] += 2
    assert p.game.get_action_transaction('one')['transaction_state'] == 'applied'
    p.screen(4, _source_seq=11, click_completed_nonce='one')
    now[0] += 2
    assert p.game.get_action_transaction('one')['transaction_state'] == 'settled'


@pytest.mark.parametrize("menu", [None, "menu"])
def test_late_click_evidence_settles_without_replacing_a_newer_menu_frame(monkeypatch, menu):
    now = fake_clock(monkeypatch)
    p = scenario()
    p.admit()
    p.final(click_render_pending=True)
    if menu:
        p.game.set_pending_request(dict(type='choice_request', id=menu, choices=['New'],
                                        _source_id='owned-shim', _source_seq=5))
    p.screen(5, choice_request_id=menu, _source_seq=7)
    p.screen(4, choice_request_id=menu, _source_seq=6, click_completed_nonce='one',
             snapshot_texts=['obsolete'])
    now[0] += 2
    tx = p.game.get_action_transaction('one')
    assert tx['transaction_state'] == 'settled' and tx['settled_by'] == 'click_render_completed'
    assert tx['settled_screen']['_source_seq'] == 6 and 'snapshot_texts' not in tx['settled_screen']
    assert p.game.get_state()['game_state']['_source_seq'] == 7


@pytest.mark.parametrize('invalid', ['nonce', 'source', 'timeline', 'lane', 'sequence',
                                   'no_request', 'no_click', 'failed', 'choice', 'story'])
def test_unowned_or_non_screen_completion_cannot_release_act(monkeypatch, invalid):
    now = fake_clock(monkeypatch); p = scenario(); p.admit()
    final_fields = dict(click_render_pending=True)
    if invalid == 'no_request': final_fields['click_render_pending'] = False
    if invalid == 'no_click': final_fields['click_executed'] = False
    if invalid == 'failed': final_fields['success'] = False
    if invalid == 'choice': final_fields['interaction_type'] = 'choice'
    if invalid == 'story': final_fields['story_entry'] = True
    receipt = p.final(**final_fields)
    fields = dict(click_completed_nonce='one')
    if invalid == 'nonce': fields['click_completed_nonce'] = 'other'
    if invalid == 'source': fields.update(_source_id='retired', _shim_instance='retired')
    if invalid == 'timeline': fields['timeline_serial'] = -1
    if invalid == 'lane': fields['_source_lane'] = 'screenshot'
    if invalid == 'sequence': fields['_source_seq'] = receipt['_source_seq'] - 1
    p.screen(**fields); now[0] += 2
    assert p.game.get_action_transaction('one')['transaction_state'] != 'settled'


@pytest.mark.parametrize('version', list(RECORDS))
@pytest.mark.parametrize('outcome', ['success', 'binding', 'timeout'])
def test_sdk_hover_pair_releases_once_in_original_scope(version, outcome):
    p = setup(version); calls = []
    class Hover:
        def __call__(self):
            p.owner.scope['tip'] = 'tip'
        def unhovered(self):
            assert p.ns['renpy'].current_screen() is p.owner
            calls.append('hover.unhovered')
    p.owner.child.hovered = Hover()
    p.owner.child.unhovered = [lambda: calls.append('unhovered'),
                             p.sdk.SetScreenVariable('tip', None)]
    p.queue(); p.ns['_vnf_execute_native_action_once']()
    if outcome == 'binding': p.owner.child.action.callable = lambda: None
    if outcome == 'timeout': p.e.p.env['now'] += 6
    else: p.frame()
    p.ns['_vnf_execute_native_action_once'](); p.ns['_vnf_execute_native_action_once']()
    if outcome == 'success':
        assert p.owner.scope['tip'] == 'tip' and calls == []
        p.ns['_vnf_leave_target_hover_claim']()
        p.ns['_vnf_leave_target_hover_claim']()
    assert p.owner.scope['tip'] is None
    assert calls == ['hover.unhovered', 'unhovered']
    assert p.ending()[0]['success'] is (outcome == 'success')


def test_native_focus_owns_hover_without_double_entry_or_synthetic_exit():
    p = setup(); calls = []
    p.owner.child.hovered = lambda: calls.append('hover')
    p.owner.child.unhovered = lambda: calls.append('unhover')
    p.ns['renpy'].display.focus.get_focused = lambda: p.owner.child
    p.queue(); p.ns['_vnf_execute_native_action_once']()
    assert calls == []
    assert p.ending()[0]['success'] is True


@pytest.mark.parametrize('boundary', ['load', 'rollback', 'owner', 'context'])
def test_old_hover_callbacks_never_run_in_new_story(boundary):
    p = setup(); calls = []
    p.owner.child.unhovered = lambda: calls.append('old-unhover')
    p.queue(); p.ns['_vnf_execute_native_action_once']()
    if boundary in ('load', 'rollback'):
        p.ns['_vnf_remember_command_result'] = lambda *a: None
        p.ns['_vnf_cancel_unexecuted_native_actions'](boundary)
    elif boundary == 'owner':
        p.e.layers['screens'].clear(); p.e.add('owned', label='Sword')
    else:
        p.e.p.contexts[-1].current = 'new-node'
    p.frame(); p.ns['_vnf_execute_native_action_once']()
    assert calls == [] and p.effects == []


def test_cleanup_failure_preserves_original_control_flow():
    p = setup()
    class ControlFlow(BaseException): pass
    p.ns['_VNF_CONTROL_EXCEPTIONS'] = (ControlFlow,)
    def hover(): raise ControlFlow('original')
    def unhover(): raise RuntimeError('cleanup')
    p.owner.child.hovered = hover; p.owner.child.unhovered = unhover
    p.queue()
    with pytest.raises(ControlFlow, match='original'):
        p.ns['_vnf_execute_native_action_once']()
    assert p.ending()[0]['click_executed'] is False


@pytest.mark.parametrize('boundary', [None, 'timeline', 'context', 'owner', 'disable'])
def test_executor_arms_completion_only_for_its_next_render(boundary):
    p = setup(); p.queue(); p.ns['_vnf_execute_native_action_once']()
    p.frame(); p.ns['_vnf_execute_native_action_once']()
    assert p.ending()[0]['click_render_pending'] is True
    ready = p.ns['_vnf_click_render_ready']
    assert ready() is None  # Still the click's pre-execution rendered frame.
    if boundary == 'timeline': p.ns['_vnf_runtime'].timeline_serial += 1
    if boundary == 'context': p.e.p.contexts[-1].current = 'new-node'
    if boundary == 'owner': p.e.layers['screens'].clear()
    if boundary == 'disable': p.ns['vnf_player'].enabled = False
    p.frame()
    assert (ready() is not None) is (boundary is None)


def test_owned_postclick_scrape_publishes_completion_even_when_unchanged():
    p = setup(); p.queue(); p.ns['_vnf_execute_native_action_once']()
    p.frame(); p.ns['_vnf_execute_native_action_once'](); p.frame()
    p.e.publish()
    frames = [e for e in p.e.p.events if e.get('click_completed_nonce') == 'target-hover']
    assert len(frames) == 1 and frames[0]['type'] == 'game_state'
    assert frames[0]['_source_seq'] > p.ending()[0]['_source_seq']
    p.e.publish()
    assert len([e for e in p.e.p.events if e.get('click_completed_nonce')]) == 1


@pytest.mark.parametrize('version', list(RECORDS))
@pytest.mark.parametrize('plain_label', [False, True])
def test_successful_selection_survives_until_no_hover_use(version, plain_label):
    from test_autoskip_handover import Button, Container
    from test_modal_reachability import controls
    p = setup(version); calls = []; sword = p.owner.child
    sword.action = p.sdk.SetScreenVariable('selection', 'Sword')
    sword.unhovered = [lambda: calls.append('leave-Sword'),
                      p.sdk.SetScreenVariable('selection', None)]
    p.queue(); p.ns['_vnf_execute_native_action_once'](); p.frame()
    p.ns['_vnf_execute_native_action_once']()
    assert p.owner.scope['selection'] == 'Sword' and calls == []
    def use(value):
        calls.append(('used', value)); return value
    label = 'Use' if plain_label else 'Use Sword'
    button = Button(label, p.sdk.Function(use, p.owner.scope['selection']))
    p.owner.child = Container(sword, button)
    p.owner.children = [p.owner.child]
    p.frame()
    iid = next(iid for text, iid in controls(p.e.publish()) if text == label)
    p.ns['_vnf_cmd_act']('act', dict(id=iid, nonce='use'))
    with pytest.raises(p.end):
        p.ns['_vnf_execute_native_action_once']()
    assert calls == [('used', 'Sword'), 'leave-Sword']


def test_next_hover_releases_old_claim_and_revalidates_target():
    from test_autoskip_handover import Button, Container
    from test_modal_reachability import controls
    p = setup(); calls = []; sword = p.owner.child
    other = Button('Potion', p.sdk.Function(lambda: calls.append('wrong-click')))
    other.hovered = lambda: calls.append('new-hover')
    sword.unhovered = lambda: setattr(other, 'sensitive', False)
    p.owner.child = Container(sword, other)
    p.owner.children = [p.owner.child]
    p.queue(); p.ns['_vnf_execute_native_action_once'](); p.frame()
    p.ns['_vnf_execute_native_action_once']()
    iid = next(iid for text, iid in controls(p.e.publish()) if text == 'Potion')
    p.ns['_vnf_cmd_act']('act', dict(id=iid, nonce='potion'))
    p.ns['_vnf_execute_native_action_once']()
    assert calls == []
    assert any(e.get('nonce') == 'potion' and e.get('success') is False for e in p.e.p.events)


def test_unhover_control_flow_stops_next_activation_and_is_not_swallowed():
    from test_autoskip_handover import Button, Container
    from test_modal_reachability import controls
    p = setup(); calls = []; sword = p.owner.child
    class NativeJump(BaseException): pass
    p.ns['_VNF_CONTROL_EXCEPTIONS'] = (NativeJump,)
    def leave(): raise NativeJump('leaving')
    sword.unhovered = leave
    other = Button('Potion', p.sdk.Function(lambda: calls.append('wrong-click')))
    other.hovered = lambda: calls.append('wrong-hover')
    p.owner.child = Container(sword, other); p.owner.children = [p.owner.child]
    p.queue(); p.ns['_vnf_execute_native_action_once'](); p.frame()
    p.ns['_vnf_execute_native_action_once']()
    iid = next(iid for text, iid in controls(p.e.publish()) if text == 'Potion')
    p.ns['_vnf_cmd_act']('act', dict(id=iid, nonce='potion'))
    with pytest.raises(NativeJump, match='leaving'):
        p.ns['_vnf_execute_native_action_once']()
    assert calls == []
    assert p.ns['_vnf_runtime'].target_hover_claim is None
    assert any(e.get('nonce') == 'potion' and e.get('success') is False for e in p.e.p.events)


def test_native_focus_handoff_owns_exit_without_duplicate_unhover():
    p = setup(); calls = []
    p.owner.child.unhovered = lambda: calls.append('unhover')
    p.queue(); p.ns['_vnf_execute_native_action_once'](); p.frame()
    p.ns['_vnf_execute_native_action_once']()
    p.ns['renpy'].display.focus.get_focused = lambda: p.owner.child
    p.ns['_vnf_leave_target_hover_claim']()
    assert calls == [] and p.ns['_vnf_runtime'].target_hover_claim is None


@pytest.mark.parametrize('same_owner', [False, True])
def test_native_focus_handoff_survives_sdk_widget_rebuild(same_owner):
    from test_autoskip_handover import Button
    p = setup(); calls = []
    p.owner.child.full_focus_name = ('Sword', 0)
    p.owner.child.unhovered = lambda: calls.append('unhover')
    p.queue(); p.ns['_vnf_execute_native_action_once'](); p.frame()
    p.ns['_vnf_execute_native_action_once']()
    rebuilt = Button('Sword', p.owner.child.action)
    rebuilt.full_focus_name = ('Sword', 0)
    p.owner.child = rebuilt; p.owner.children = [rebuilt]
    focus = p.ns['renpy'].display.focus
    focus.get_focused = lambda: rebuilt
    focus.screen_of_focused = p.owner if same_owner else object()
    p.ns['_vnf_leave_target_hover_claim']()
    assert calls == ([] if same_owner else ['unhover'])


@pytest.mark.parametrize('changed', [False, True])
def test_full_outbox_keeps_occurrence_but_refreshes_unadmitted_frame(changed):
    p = setup(); p.queue(); p.ns['_vnf_execute_native_action_once']()
    p.frame(); p.ns['_vnf_execute_native_action_once'](); p.frame()
    push = p.ns['_vnf_client'].push_event; attempts = []
    def admit(event, **kw):
        if event.get('click_completed_nonce'):
            attempts.append(dict(event))
            if len(attempts) == 1: return None
        return push(event, **kw)
    p.ns['_vnf_client'].push_event = admit
    p.e.publish()
    assert p.ns['_vnf_runtime'].click_render_pending is not None
    if changed:
        p.e.add('successor', label='New inventory page')
        p.frame()
    p.e.publish()
    assert p.ns['_vnf_runtime'].click_render_pending is None
    assert len(attempts) == 2
    assert attempts[0]['click_completed_nonce'] == attempts[1]['click_completed_nonce']
    if changed:
        assert 'New inventory page' not in repr(attempts[0])
        assert 'New inventory page' in repr(attempts[1])
    else:
        assert attempts[0] == attempts[1]


def test_admitted_click_completion_detaches_nested_runtime_values():
    p = setup(); p.queue(); p.ns['_vnf_execute_native_action_once']()
    p.frame(); p.ns['_vnf_execute_native_action_once'](); p.frame()
    shared = {'Gold': {'value': 5}}
    push = p.ns['_vnf_client'].push_event
    admitted = []
    def capture(event, **kwargs):
        if event.get('click_completed_nonce'):
            admitted.append(event)
        return push(event, **kwargs)
    p.ns['_vnf_client'].push_event = capture
    p.ns['_vnf_push_game_state'](
        dict(texts=[], choices=[], value_map={}, buttons=[]), [], [],
        inventory_stats=([], shared, 1))
    assert len(admitted) == 1
    shared['Gold']['value'] = 8
    assert admitted[0]['stats']['Gold']['value'] == 5


@pytest.mark.parametrize('replacement', ['callback', 'none', 'widget'])
def test_previous_unhover_refreshes_target_hover_and_focus_plan(replacement):
    from test_autoskip_handover import Button, Container
    from test_modal_reachability import controls
    p = setup(); calls = []; sword = p.owner.child
    other = Button('Potion', p.sdk.Function(lambda: calls.append('click')))
    other.hovered = lambda: calls.append('old-hover')
    container = Container(sword, other)
    p.owner.child = container; p.owner.children = [container]
    latest = [other]
    def leave():
        if replacement == 'widget':
            current = Button('Potion', other.action)
            container.children[1] = current; container.child = current
            latest[0] = current
        latest[0].hovered = None if replacement == 'none' else lambda: calls.append('new-hover')
    sword.unhovered = leave
    p.queue(); p.ns['_vnf_execute_native_action_once'](); p.frame()
    p.ns['_vnf_execute_native_action_once']()
    iid = next(iid for text, iid in controls(p.e.publish()) if text == 'Potion')
    p.ns['_vnf_cmd_act']('act', dict(id=iid, nonce='potion'))
    plans = []; prepare = p.ns['_vnf_prepare_focus_actions']
    def capture(actions, widget, owner):
        plans.append((actions, widget, owner)); return prepare(actions, widget, owner)
    p.ns['_vnf_prepare_focus_actions'] = capture
    p.ns['_vnf_execute_native_action_once'](); p.frame()
    p.ns['_vnf_execute_native_action_once']()
    assert calls == (['click'] if replacement == 'none' else ['new-hover', 'click'])
    assert plans[0][1] is latest[0] and plans[0][2] is p.owner
    assert plans[0][0][0] is latest[0].hovered
    assert any(e.get('nonce') == 'potion' and e.get('success') is True
               and e.get('click_executed') for e in p.e.p.events)
