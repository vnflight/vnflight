"""Native agent callback boundaries, with all browser I/O replaced by recorders."""
import textwrap
from types import SimpleNamespace as NS
import webbrowser

import pytest

from native_input_submission_helpers import DISPATCH, execute_sdk, install_input_dispatch, load_shim
from sdk_drag_native import engine_drag
from test_external_link_policy import prepare, RECORDS, URL
from test_native_input_submission import scenario, VERSIONS
from test_shim_static import exec_shim_nodes, shim_nodes
from vnflight.shim_schema import shim_payload_error


def input_model(monkeypatch, kind, version='8.5.2', masked=False, swallow=False):
    p = scenario(version, kind=kind, masked=masked and version != '6.99.4')
    install_input_dispatch(p)
    p.opened = []
    for name in ('open', 'open_new', 'open_new_tab'):
        monkeypatch.setattr(webbrowser, name, p.opened.append)
    p.renpy.exports.open_url = p.opened.append
    p.ns['_vnf_sys_mod'] = NS(_vnf_patch_originals={})
    p.ns['vnf_player'].external_links = 'return'
    native = dict(Action=type('Action', (), {}), DictEquality=type('DictEquality', (), {}), renpy=p.renpy)
    row = RECORDS[version]
    exec(compile(row['source'], row['path'], 'exec'), native)
    p.renpy.store.OpenURL = native['OpenURL']
    p.runtime.action_binding_types = p.ns['_vnf_capture_sdk_action_types']()
    load_shim(('_vnf_guard_hook', '_vnf_save_original', '_VNFPublicCallable',
               '_vnf_install_external_url_guards', '_vnf_wrap_open_url_action',
               '_vnf_wrap_browser_opener', '_vnf_guard_external_url', '_vnf_open_url_wrapper'), p.ns)
    p.ns['_vnf_install_external_url_guards']()
    answer = p.answer

    def before_publication():
        widget = p.widgets['owned']
        if masked:
            widget.mask = '*'

        def callback(*args):
            p.calls.append('before')
            try:
                native['OpenURL'](URL + '/' + widget.content)()
            except Exception:
                if not swallow:
                    raise
                p.calls.append('caught')
            return 'validated-result'

        if kind == 'action':
            widget.action = [lambda: p.calls.append('sibling'), [native['OpenURL'](URL)]]
        elif kind == 'value':
            widget.value.enter = callback
        elif kind == 'truth':
            class Value:
                def __bool__(self):
                    webbrowser.open_new(URL + '/truth/' + widget.content)
                    return True

                def enter(self):
                    return 'ok'
            widget.changed = None
            widget.value = Value()
        elif kind == 'descriptor':
            class Value:
                @property
                def enter(self):
                    webbrowser.open_new(URL + '/enter/' + widget.content)
                    return lambda: 'ok'
            widget.changed = None
            widget.value = Value()
        else:
            widget.changed = callback
        return answer()
    p.answer = before_publication
    return p


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('masked', [False, True])
def test_sdk_changed_returns_blocked_link_without_disclosing_masked_input(monkeypatch, version, masked):
    p = input_model(monkeypatch, 'changed', version, masked)
    p.run()
    assert p.opened == [] and p.calls == ['before']
    event, = [e for e in p.client.events if e['type'] == 'input_resolved']
    assert event['success'] is False and event['outcome_unconfirmed']
    assert event['external_link_returned'] and event['opened'] is False
    assert shim_payload_error(event) is None
    if masked:
        assert 'abc123' not in repr(p.client.events)
    else:
        assert event['urls'] == [URL + '/abc123']
    assert p.runtime.agent_action_depth == 0
    p.renpy.store.OpenURL(URL)()
    assert p.opened == [URL]


@pytest.mark.parametrize('policy', ['return', 'open'])
def test_sdk_enter_preflights_nested_lists_before_any_sibling(monkeypatch, policy):
    p = input_model(monkeypatch, 'action')
    p.ns['vnf_player'].external_links = policy
    p.run()
    if policy == 'open':
        assert p.opened == [URL] and p.calls == ['sibling']
    else:
        assert p.opened == p.calls == []
        event, = [e for e in p.client.events if e['type'] == 'input_resolved']
        assert event['urls'] == [URL] and not event['success']
        assert 'typed' in event['reason']


@pytest.mark.parametrize('version', ['7.5.2', '8.5.2'])
def test_sdk_value_enter_preserves_caught_link_and_native_return(monkeypatch, version):
    p = input_model(monkeypatch, 'value', version, swallow=True)
    assert p.run() == 'validated-result'
    assert p.opened == [] and p.calls == ['before', 'caught']
    event, = [e for e in p.client.events if e['type'] == 'input_resolved']
    assert event['success'] and event['urls'] == [URL + '/abc123']


def test_swallowed_hover_link_survives_target_revalidation_and_click(monkeypatch):
    p = prepare(monkeypatch)

    def hovered():
        try:
            webbrowser.open_new(URL)
        except Exception:
            p.effects.append('caught')

    p.owner.child.hovered = p.sdk.Function(hovered)
    p.queue()
    p.execute()
    p.frame()
    p.execute()
    assert not p.opened and 'caught' in p.effects
    receipt, = p.ending()
    assert receipt['urls'] == [URL] and receipt['outcome_unconfirmed']
    assert receipt['target_hovered'] and receipt['click_executed']


def test_unhover_preflights_siblings_and_preserves_native_action_error(monkeypatch):
    p = prepare(monkeypatch)

    def fail():
        raise ValueError('game error')

    p.owner.child.hovered = p.sdk.Function(lambda: None)
    p.owner.child.unhovered = [p.sdk.Function(lambda: p.effects.append('sibling')), p.open_url(URL)]
    p.owner.child.action = p.sdk.Function(fail)
    p.queue()
    p.execute()
    p.frame()
    with pytest.raises(ValueError, match='game error'):
        p.execute()
    assert not p.opened and 'sibling' not in p.effects
    receipt, = p.ending()
    assert receipt['urls'] == [URL] and 'game error' in receipt['error']
    assert receipt['click_executed'] and not receipt['success']


def drag_model(monkeypatch):
    p = prepare(monkeypatch)
    ns = p.ns
    rt, renpy = ns['_vnf_runtime'], ns['renpy']
    exec_shim_nodes(shim_nodes('_vnf_drag_observe_run', '_vnf_drag_native_event',
                    '_vnf_drag_return_value', '_vnf_drag_event_current', '_vnf_drag_scope_current',
                    '_vnf_drag_owner_scope_current', '_vnf_drag_finish', '_vnf_drag_readback',
                    '_vnf_wire_number'), ns)
    renpy.display.core.IgnoreEvent = type('IgnoreEvent', (Exception,), {})
    rt.drag_pygame = pg = NS(MOUSEBUTTONDOWN=1, MOUSEMOTION=2, MOUSEBUTTONUP=3)
    sdk = dict(renpy=renpy, pygame=pg, run=ns['_vnf_drag_observe_run'],
               redraw=lambda *a: None, map_event=lambda ev, name: name == 'drag_deactivate')
    native = {}
    execute_sdk(DISPATCH['8.5.2']['run'], native)
    row = engine_drag('852')['drag_event']
    exec(compile(textwrap.dedent(row['source']), row['path'], 'exec'), sdk)
    rt.drag_originals = {'run': native['run'], 'drag_event': sdk['event']}
    p.receipts = []
    ns['_vnf_drag_cleanup'] = lambda op, retained: 'retained'
    ns['_vnf_publish_command_result'] = lambda nonce, event, deliver: p.receipts.append(event)
    target = NS(set_style_prefix=lambda *a: None, dropped=None)
    group = NS(get_best_drop=lambda joined: target, positions={})
    p.source = source = NS(is_focused=lambda: True, drag_joined=lambda d: [(d, 0, 0)],
        get_drag_from_name=lambda d: d, drag_moved=True, drag_group=group, drag_name='tile',
        dragging=None, dragged=None, drag_offscreen=False, alternate=None, snapping=False,
        last_drop=target, old_position=None, mouse_drop=False, update_style_prefix=lambda: None,
        set_style_prefix=lambda *a: None, parent_width=800, parent_height=600, x=40, y=40,
        w=30, h=30, last_x=40, last_y=40, grab_x=3, grab_y=3, at=0)
    grab = [source]
    p.focus.get_grab = lambda: grab[0]
    p.focus.set_grab = lambda v: grab.__setitem__(0, v)
    rt.poll_enabled_token = object()
    rt.drag_frame_serial = 1
    rt.drag_operation = op = dict(source=source, active=True, token=object(),
        pending=dict(sequence=3, type=pg.MOUSEBUTTONUP), enabled_token=rt.poll_enabled_token,
        context=renpy.game.context(), timeline=rt.timeline_serial, client=ns['_vnf_client'],
        computed_target=target, computed_target_status='observed', source_control_id='input:Gem',
        computed_target_control_id='input:Socket', target_control_id='input:Socket',
        callbacks=[], callback_status='complete', released=False, terminal=False, nonce='one',
        pressed=True, moved=True, initial_position=(0, 0), input_started=True)
    ev = NS(type=pg.MOUSEBUTTONUP, _vnf_drag_token=op['token'], _vnf_drag_sequence=3)
    p.release = lambda: ns['_vnf_drag_native_event'](source, ev, 3, 3, 0)
    return p


@pytest.mark.parametrize('mode', ['callback', 'list', 'caught', 'open'])
def test_sdk_drag_release_blocks_external_calls_preserving_partial_gesture(monkeypatch, mode):
    p = drag_model(monkeypatch)

    def dragged(drags, drop):
        p.effects.append('before')
        try:
            webbrowser.open_new(URL)
        except Exception:
            if mode != 'caught':
                raise
        return 'native-result'

    if mode == 'open':
        p.ns['vnf_player'].external_links = 'open'
    p.source.dragged = ([lambda *a: p.effects.append('sibling'), p.open_url(URL)]
                        if mode == 'list' else dragged)
    result = p.release()
    assert p.effects == ([] if mode == 'list' else ['before'])
    assert p.opened == ([URL] if mode == 'open' else [])
    receipt, = p.receipts
    assert shim_payload_error(receipt) is None
    assert receipt['execution_applied'] and receipt['release_delivered'] and not receipt['retry_safe']
    if mode != 'open':
        assert receipt['urls'] == [URL] and receipt['outcome_unconfirmed']
    assert receipt['gesture_completed'] == (mode in ('open', 'caught'))
    assert result == ('native-result' if mode in ('open', 'caught') else None)
    assert p.ns['_vnf_runtime'].agent_action_depth == 0


def test_staged_hover_caught_link_survives_timeline_cancellation(monkeypatch):
    p = prepare(monkeypatch)

    def hovered():
        try:
            webbrowser.open_new(URL)
        except Exception:
            pass

    p.owner.child.hovered = p.sdk.Function(hovered)
    p.queue()
    p.execute()
    p.ns['_vnf_cancel_unexecuted_native_actions']('timeline change')
    receipt, = p.ending()
    assert not p.opened and receipt['urls'] == [URL]
    assert receipt['outcome_unconfirmed'] and not receipt['click_executed']
    assert not receipt['success'] and 'cancelled' in receipt['error']


def test_unowned_sdk_drag_release_keeps_human_link_authority(monkeypatch):
    p = drag_model(monkeypatch)

    def dragged(drags, drop):
        webbrowser.open_new(URL)
        return 'human'

    p.source.dragged = dragged
    event = NS(type=p.ns['_vnf_runtime'].drag_pygame.MOUSEBUTTONUP)
    assert p.ns['_vnf_drag_native_event'](p.source, event, 3, 3, 0) == 'human'
    assert p.opened == [URL] and p.receipts == []


def test_drag_drop_predicate_is_inside_guard_without_run_dispatch(monkeypatch):
    p = drag_model(monkeypatch)

    def best_drop(joined):
        webbrowser.open_new(URL)

    p.source.drag_group.get_best_drop = best_drop
    assert p.release() is None
    receipt, = p.receipts
    assert not p.opened and receipt['urls'] == [URL]
    assert receipt['outcome_unconfirmed'] and receipt['execution_applied']
    assert not receipt['gesture_completed'] and not receipt['retry_safe']


@pytest.mark.parametrize('version', VERSIONS)
@pytest.mark.parametrize('default', ['', 'a', 'other'])
def test_masked_input_filters_run_inside_agent_link_scope(monkeypatch, version, default):
    p = input_model(monkeypatch, 'changed', version, masked=True)
    answer = p.answer

    class Allow:
        def search(self, char):
            webbrowser.open_new(URL + '/allow/' + char)
            return True

    def before():
        widget = p.widgets['owned']
        widget.content = default
        widget.allow = Allow()
        return answer()

    p.answer = before
    p.run()
    assert p.opened == [] and not p.calls
    event, = [e for e in p.client.events if e['type'] == 'input_resolved']
    assert event['success'] is False and event['external_link_returned']
    assert event['urls'] == ['[masked]']
    assert p.runtime.agent_action_depth == 0


@pytest.mark.parametrize('version', ['7.5.2', '8.5.2'])
@pytest.mark.parametrize('kind', ['truth', 'descriptor'])
def test_masked_enter_descriptor_runs_inside_agent_link_scope(monkeypatch, version, kind):
    p = input_model(monkeypatch, kind, version, masked=True)
    p.run()
    assert p.opened == []
    event, = [e for e in p.client.events if e['type'] == 'input_resolved']
    assert event['success'] is False and 'abc123' not in repr(p.client.events)
    if kind == 'descriptor':
        # A computed Enter is refused before typing, so its getter never runs.
        assert 'external_link_returned' not in event and 'Nothing was entered' in event['reason']
    else:
        assert event['external_link_returned'] and event['urls'] == ['[masked]']


@pytest.mark.parametrize('version', ['7.5.2', '8.5.2'])
@pytest.mark.parametrize('phase', ['preflight', 'callback', 'hover', 'cancel', 'cleanup', 'late-mask'])
def test_masked_form_submit_keeps_blocked_links_private(monkeypatch, version, phase):
    from native_input_submission_helpers import make_model
    p = prepare(monkeypatch, version)
    m = make_model(version)
    secret = 'fixture-private-answer'
    field = m.Input(dict(default='', editable=True, length=None, pixel_width=None,
                         allow=None, exclude='{}', mask=None if phase == 'late-mask' else '*'))
    field.update_text(secret, True)
    p.ns['renpy'].display.behavior.Input = m.Input
    p.owner.children.append(field)
    url = URL + '/' + field.content

    def caught():
        try:
            webbrowser.open_new(url)
        except Exception:
            p.effects.append('caught')

    def fail():
        raise ValueError(url)

    if phase == 'preflight':
        p.owner.child.action = [p.sdk.Function(lambda: p.effects.append('sibling')), p.open_url(url)]
    elif phase in ('hover', 'cancel'):
        p.owner.child.hovered = p.sdk.Function(caught)
    elif phase == 'cleanup':
        p.owner.child.hovered = p.sdk.Function(lambda: None)
        p.owner.child.action = p.sdk.Function(fail)
        p.owner.child.unhovered = [p.sdk.Function(lambda: p.effects.append('sibling')), p.open_url(url)]
    else:
        p.owner.child.action = p.sdk.Function(caught)

    p.queue()
    # The published privacy contract survives a screen update. A later
    # mask must also apply even if the form started out unmasked.
    field.mask = '*' if phase == 'late-mask' else None
    p.execute()
    if phase == 'cancel':
        p.ns['_vnf_cancel_unexecuted_native_actions']('timeline change')
    elif phase in ('hover', 'cleanup'):
        p.frame()
        if phase == 'cleanup':
            with pytest.raises(ValueError, match=secret):
                p.execute()
        else:
            p.execute()
    receipt, = p.ending()
    assert not p.opened and 'sibling' not in p.effects
    assert receipt['external_link_returned'] and not receipt['opened']
    assert receipt['urls'] == ['[masked]']
    assert secret not in repr(p.e.p.events)
    assert not shim_payload_error(receipt)
    assert receipt['success'] is (phase not in ('cancel', 'cleanup'))
    if phase == 'preflight':
        assert not receipt['execution_applied'] and not receipt['click_executed']
    else:
        assert receipt['outcome_unconfirmed']


def test_mask_observed_at_hover_survives_cancellation_after_unmask(monkeypatch):
    p = prepare(monkeypatch)

    def hovered():
        p.owner.child.child.mask = '*'
        try:
            webbrowser.open_new(URL)
        except Exception:
            pass

    p.owner.child.hovered = p.sdk.Function(hovered)
    p.queue()
    p.execute()
    p.owner.child.child.mask = None
    p.ns['_vnf_cancel_unexecuted_native_actions']('timeline change')
    receipt, = p.ending()
    assert not p.opened and receipt['urls'] == ['[masked]']
    assert not receipt['success'] and receipt['target_hovered']


def test_retained_private_hover_cannot_send_url_to_next_click(monkeypatch):
    p = prepare(monkeypatch)
    field = type(p.owner.child.child)('private')
    field.mask = '*'
    p.owner.children.append(field)
    p.owner.child.hovered = p.sdk.Function(lambda: None)
    p.owner.child.unhovered = p.open_url(URL)
    p.queue()
    p.execute()
    p.frame()
    p.execute()
    assert p.ns['_vnf_runtime'].target_hover_claim is not None
    field.mask = None
    observed = []
    p.ns['_vnf_leave_target_hover_claim'](external_urls=observed)
    assert not p.opened and observed == ['[masked]']
    result = p.ns['_vnf_observed_external_result'](observed, error=URL)
    assert URL not in repr(result)


@pytest.mark.parametrize('phase', ['exception', 'click', 'cleanup', 'cancel', 'replaced'])
def test_privacy_follows_the_last_native_callback_even_without_a_link(monkeypatch, phase):
    p = prepare(monkeypatch)
    secret = 'fixture-private-answer'
    field = type(p.owner.child.child)('Field')
    field.mask = '*' if phase == 'exception' else None
    p.owner.children.append(field)

    def mask():
        field.mask = '*'

    def caught():
        try:
            webbrowser.open_new(URL + '/' + secret)
        except Exception:
            pass

    def leave():
        if phase == 'cleanup':
            mask()
        caught()

    def fail():
        raise ValueError(secret)

    p.owner.child.hovered = p.sdk.Function(caught if phase in ('cancel', 'replaced') else lambda: None)
    if phase == 'exception':
        p.owner.child.action = p.sdk.Function(fail)
    elif phase in ('click', 'cleanup'):
        p.owner.child.action = p.sdk.Function(mask if phase == 'click' else lambda: None)
        p.owner.child.unhovered = p.sdk.Function(leave)
    p.queue()
    p.execute()
    if phase == 'cancel':
        mask()
        p.ns['_vnf_cancel_unexecuted_native_actions']('timeline change')
    else:
        p.frame()
        if phase == 'exception':
            with pytest.raises(ValueError, match=secret):
                p.execute()
        elif phase == 'replaced':
            mask()
            p.ns['_vnf_runtime']._vnf_native_action_queue = lambda: None
            p.execute()
        else:
            p.execute()
            assert p.ns['_vnf_runtime'].target_hover_claim is not None
            field.mask = None  # Redraw before an unrelated click releases this hover.
            # The next click runs the retained unhover and can run the
            # same callback again while settling its own hover.
            p.owner.child.action = p.sdk.Function(lambda: None)
            p.frame()
            target = next(row for row in p.e.publish()['_decision_interactions']
                          if row['display_label'] == 'Sword')
            p.ns['_vnf_cmd_act']('act', dict(id=target['id'], nonce='next'))
            p.execute()
            p.frame()
            p.execute()
            next_receipt, = [e for e in p.e.p.events if e.get('nonce') == 'next'
                             and e.get('execution_pending') is False]
            assert next_receipt['urls'] == ['[masked]']
    receipt, = p.ending()
    assert not p.opened and secret not in repr(p.e.p.events)
    assert not shim_payload_error(receipt)
    if phase == 'exception':
        assert not receipt['success'] and receipt['reason'] == 'native_exception'
        assert receipt['error'] and 'urls' not in receipt
    elif phase in ('cancel', 'replaced'):
        assert not receipt['success'] and receipt['urls'] == ['[masked]']
        assert receipt['target_hovered'] and not receipt['click_executed']
    else:
        assert receipt['success'] and receipt['click_executed']


def test_private_unhover_error_cannot_escape_through_a_different_click(monkeypatch):
    from test_autoskip_handover import Button
    p = prepare(monkeypatch)
    secret = 'fixture-private-answer'
    field = type(p.owner.child.child)('Field')
    field.mask = '*'
    other = Button('Other', p.sdk.Function(lambda: p.effects.append('clicked')))
    other.hovered = p.sdk.Function(lambda: p.effects.append('hovered'))
    p.owner.children.extend([field, other])

    def fail():
        raise ValueError(secret)

    p.owner.child.hovered = p.sdk.Function(lambda: None)
    p.owner.child.unhovered = p.sdk.Function(fail)
    p.queue()
    p.execute()
    p.frame()
    p.execute()
    assert p.ns['_vnf_runtime'].target_hover_claim is not None
    field.mask = None
    target = next(row for row in p.e.publish()['_decision_interactions']
                  if row['display_label'] == 'Other')
    p.ns['_vnf_cmd_act']('act', dict(id=target['id'], nonce='other'))
    with pytest.raises(ValueError, match=secret):
        p.execute()
    receipt, = [e for e in p.e.p.events if e.get('nonce') == 'other' and e.get('execution_pending') is False]
    assert not receipt['success'] and receipt['reason'] == 'native_exception'
    assert secret not in repr(p.e.p.events)
    assert 'clicked' not in p.effects and 'hovered' not in p.effects
