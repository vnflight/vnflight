"""Every displayed menu row through the shim, HTTP bridge, and public handlers.

The 25 recorded menu shapes plus duplicate values and blank labels are exercised
before/after/no screen scrape. Expected rows come from owned source actions,
never from generated IDs or the normalization code under test. One HTTP server
per menu shape avoids a server shutdown delay for every individual action, while
each shape reports its own result even when an earlier shape fails.
"""
import json
import threading
import time
import uuid

import pytest

from credential_helpers import agent_environment, poll_shim_command, post_shim_row, provision
from test_modal_reachability import engine
from test_session_runtime import running_bridge  # noqa: F401
from test_shim_static import exec_shim_nodes, shim_nodes
from test_visible_action_scrape import Button, ChoiceReturn, ShowIf
from vnflight import handlers
from vnflight.jsonl_store import JsonlStore
from vnflight.session_runtime import open_session


BASE = [('Warm greeting', 'warm', 'ok'), ('Ask about the road', 'road', 'ok'),
        ('Ask about the village', 'village', 'ok'), ('Leave', 'leave', 'ok')]
DUPLICATE_LABELS = [BASE[0], ('Leave', 'leave1', 'ok'), BASE[2], ('Leave', 'leave2', 'ok')]
DISABLED = [BASE[0], ('Bribe', 'bribe', 'disabled'), *BASE[1:]]


def shape(name, rows=BASE, **changes):
    return dict(name=name, rows=rows, ids={}, hide=(), delegated=False,
                undrawn=(), vis=None, duplicate_ids=False, custom=False) | changes


SHAPES = [
    shape('no_ids'),
    shape('all_ids', ids={row[0]: 'a' + str(i) for i, row in enumerate(BASE)}),
    shape('some_ids_first', ids={'Warm greeting': 'friendly'}),
    shape('some_ids_last', ids={'Leave': 'bye'}),
    shape('numeric_id_collide', ids={'Warm greeting': '2'}),
    shape('numeric_id_collide_last', ids={'Leave': '1'}),
    shape('duplicate_ids_all', duplicate_ids=True),
    shape('disabled_mid_some', rows=[BASE[0], (BASE[1][0], 'road', 'disabled'), *BASE[2:]],
          ids={'Warm greeting': 'friendly'}),
    shape('disabled_first_noids', rows=[('Bribe (disabled)', 'bribe', 'disabled'), *BASE[1:]]),
    shape('caption_some', rows=[('What now?', None, 'caption'), *BASE],
          ids={'Warm greeting': 'friendly'}),
    shape('caption_disabled_hidden_some', rows=[('What now?', None, 'caption'), *DISABLED],
          ids={'Warm greeting': 'friendly', 'Leave': 'bye'}, hide=('Ask about the road',)),
    shape('hidden_some', ids={'Warm greeting': 'friendly'}, hide=('Ask about the road',)),
    shape('hidden_noids', hide=('Warm greeting',)),
    shape('duplicate_labels_noids', rows=DUPLICATE_LABELS),
    shape('duplicate_labels_some', rows=DUPLICATE_LABELS, ids={'Warm greeting': 'friendly'}),
    shape('delegated_some', ids={'Warm greeting': 'friendly'}, delegated=True),
    shape('delegated_noids', delegated=True),
    shape('vis_before_some', ids={'Warm greeting': 'friendly'},
          undrawn=('Ask about the road',), vis='before'),
    shape('vis_before_noids', undrawn=('Warm greeting',), vis='before'),
    shape('vis_before_disabled_some', rows=DISABLED, ids={'Leave': 'bye'},
          undrawn=('Ask about the road',), vis='before'),
    shape('vis_after_some', ids={'Warm greeting': 'friendly'},
          undrawn=('Ask about the road',), vis='after'),
    shape('showif_some', ids={'Warm greeting': 'friendly'},
          undrawn=('Ask about the road',), vis='showif'),
    shape('showif_noids', undrawn=('Warm greeting',), vis='showif'),
    shape('showif_disabled_some', rows=DISABLED, ids={'Leave': 'bye'},
          undrawn=('Ask about the road',), vis='showif'),
    shape('showif_duplicate_labels', rows=DUPLICATE_LABELS,
          undrawn=('Warm greeting',), vis='showif'),
    shape('duplicate_values', rows=[BASE[0], (BASE[1][0], 'shared', 'ok'),
                                    (BASE[2][0], 'shared', 'ok'), BASE[3]]),
    *[shape('blank_' + name, rows=[*BASE[:2], (label, 'blank', 'ok'), BASE[3]],
            custom=(name == 'empty'))
      for name, label in [('empty', ''), ('space', ' '), ('tab', '\t')]],
    shape('duplicate_blank_labels', rows=[BASE[0], ('', 'empty', 'ok'),
                                          (' ', 'space', 'ok'), BASE[3]], custom=True),
    # Actual SDK display_menu clears this action; custom renderers above do not.
    shape('native_empty_caption', rows=[*BASE[:2], ('', None, 'caption'), BASE[3]]),
]


def displayed_label(row):
    return row[0] if row[0].strip() else '[unlabelled choice]'


def visible_sources(menu, *, visibility_observed):
    return [i for i, (label, _, kind) in enumerate(menu['rows'])
            if kind == 'ok' and label not in menu['hide']
            and not (visibility_observed and label in menu['undrawn'])]


def read_after_story(ctx, *, timeout=3.0):
    """A short wait may expire; only a fresh state proves prefix delivery."""
    deadline = time.monotonic() + timeout
    params = {'format': 'text', 'brief': False, '_result_deadline': deadline}
    result = handlers.handle_state(ctx, params)
    while result.get('unread_story'):
        assert not result.get('controls'), result
        remaining = deadline - time.monotonic()
        assert remaining > 0, ('Story delivery deadline expired', result)
        followup = handlers.handle_wait(ctx, {'format': 'text',
            'timeout': min(.2, remaining), '_min_wait': 0,
            '_result_deadline': deadline})
        assert not followup.get('error'), followup
        assert time.monotonic() < deadline, ('Story delivery deadline expired', result)
        result = handlers.handle_state(ctx, params)
        assert not result.get('error') and not result.get('_state_unavailable'), result
    assert not result.get('error') and not result.get('_state_unavailable'), result
    return result


def run_decision(peer, directory, menu, scrape, selector, source, monkeypatch):
    agent = open_session(environment=agent_environment(peer, directory, {})).client()
    base = peer.bridge_url + peer.slot_prefix
    e = engine()
    ns, p = e.ns, e.p
    ns['vnf_player'].auto_skip_single_choice = False
    ns['vnf_player'].vis_check_filter = None
    ns['vnf_player'].filter_hidden_choices = menu['vis'] in ('before', 'after')
    ns['renpy'].exports.is_sensitive = lambda action: action.get_sensitive()
    exec_shim_nodes(shim_nodes('_vnf_begin_observation', '_vnf_focus_snapshot_is_current',
                              '_vnf_disabled_choice_is_rendered', '_vnf_periodic_vis_check'), ns)
    ns['_vnf_observe_rollback_resume'] = lambda: None
    ns['_vnf_arm_request_poll'].__globals__['_vnf_start_poll_worker'] = (
        lambda kind: {'wake': threading.Event()})
    sequence, receipts, requests, invoked = 0, [], [], []
    executing = None

    def post(path, event):
        nonlocal sequence
        sequence += 1
        wire = json.loads(json.dumps(event))
        wire.update(_shim_instance=peer.fixture_shim_instance, _source_lane='story',
                    _source_id=peer.fixture_shim_instance, _source_seq=sequence)
        post_shim_row(peer, base + path, wire)

    def push(event, return_item=False):
        if event.get('type') == 'command_result' and executing is not None:
            event = dict(event, nonce=executing['nonce'])
            for field in ('instance_id', 'reset_generation'):
                if field in executing:
                    event.setdefault(field, executing[field])
            receipts.append(event)
        post('/event', event)
        return event if return_item else None

    def request(kind, req_id=None, **fields):
        identity = req_id or uuid.uuid4().hex
        event = dict(fields, type=kind, id=identity, logical_request_id=identity,
                     timeline_serial=ns['_vnf_runtime'].timeline_serial,
                     interaction_owner=ns['_vnf_context_token']())
        requests.append(event)
        post('/request', event)
        return identity

    ns['_vnf_client'].push_event = ns['_vnf_client'].push_event_sync = push
    ns['_vnf_client'].push_request = request
    ns['_vnf_client']._source_id = peer.fixture_shim_instance
    push(dict(type='context', context='in_game'))

    def adapter(actions, context):
        for action in actions:
            if action['source'] == 'choice':
                if menu['duplicate_ids']:
                    action['id'] = 'shared'
                elif action['label'] in menu['ids']:
                    action['id'] = menu['ids'][action['label']]
                if action['label'] in menu['hide']:
                    action['hidden'] = True
        return actions
    ns['_vnf_action_transforms'].append((40, adapter))

    items, actions, sensitivity = [], {}, {}
    for index, (label, value, kind) in enumerate(menu['rows']):
        action = None if kind == 'caption' else ChoiceReturn(value)
        if action is not None:
            action.label, action.location = label, p.contexts[-1].current
            actions[index], sensitivity[id(action)] = action, kind == 'ok'
        items.append((label, action))
    # Keep provenance outside action.__dict__: the SDK stand-in's equality
    # compares that dictionary, so adding a source index would alter semantics.
    monkeypatch.setattr(ChoiceReturn, '__call__', lambda self: (invoked.append(self), self.value)[1])
    monkeypatch.setattr(ChoiceReturn, 'get_sensitive', lambda self: sensitivity[id(self)])
    observed_before = menu['vis'] == 'before' or (menu['vis'] is not None and scrape == 'before_read')
    initial_sources = visible_sources(menu, visibility_observed=observed_before)
    current_sources = visible_sources(menu, visibility_observed=bool(menu['vis']))
    selected_label = displayed_label(menu['rows'][source]) if source is not None else None
    unavailable = source not in current_sources
    # A blank row has a numeric selector, but its explanatory placeholder is
    # not an action label. Require a safe refusal for typing that placeholder.
    blank_label = selector == 'label' and source is not None and not menu['rows'][source][0].strip()
    ambiguous = (selector == 'label' and not blank_label and selected_label is not None
                 and sum(displayed_label(menu['rows'][i]) == selected_label
                         for i in current_sources) > 1)
    should_refuse = unavailable or ambiguous or blank_label
    report = {}

    def read(ctx, expected):
        result = read_after_story(ctx)
        text = handlers.render_tool_result_text(result)
        controls = [row for row in agent.presented_decision['controls'] if row['source'] == 'choice']
        assert [row['label'] for row in controls] == [displayed_label(menu['rows'][i]) for i in expected]
        for row in controls:
            assert '{}: {}'.format(row['number'], row['label']) in text
        return controls

    def no_execution():
        assert not invoked and not p.ends, report
        assert not any(row.get('success') and not row.get('execution_pending')
                       for row in receipts), receipts

    def native(drawn):
        nonlocal executing
        root = e.add('vnchoice' if menu['vis'] in ('before', 'after') else 'choice')
        root.scope['items'] = list(drawn)
        root.children = []
        for label, action in drawn:
            if action is None or (not label and not menu['custom']):
                continue
            button = Button(label, action, sensitive=sensitivity[id(action)])
            if label in menu['undrawn']:
                if menu['vis'] == 'showif':
                    button = ShowIf(False, button)
                else:
                    continue
            root.children.append(button)
        root.child = root.children[-1] if root.children else None
        if menu['vis'] == 'before':
            ns['_vnf_periodic_vis_check']()
        if scrape == 'before_read':
            e.publish()
        ctx = handlers.HandlerContext(agent)
        controls = read(ctx, initial_sources)
        target = (str(controls[initial_sources.index(source)]['number']) if selector == 'number'
                  else selected_label if selector == 'label' else str(len(controls) + 1))
        if menu['vis'] == 'after':
            ns['_vnf_periodic_vis_check']()
        if scrape == 'after_read':
            e.publish()
        admitted = handlers.handle_act(ctx, {'target': target, 'wait': False})
        if admitted.get('_stale_numeric_act') and not should_refuse:
            assert selector == 'number' and (scrape == 'after_read' or menu['vis'] == 'after'), admitted
            # Unread rows before the new menu: the refusal says to call wait.
            assert admitted.get('reason') in ('stale_numbered_surface', 'unread_story'), admitted
            code, body = poll_shim_command(peer, base + '/command')
            assert code == 200 and body.get('command') is None, body
            assert not receipts
            no_execution()
            if menu['vis'] == 'after':
                # A replacement request can precede the next native scrape.
                # Refresh that binding before retrying the same source row.
                e.publish()
            refreshed = visible_sources(menu, visibility_observed=bool(menu['vis']))
            controls = read(ctx, refreshed)
            target = str(controls[refreshed.index(source)]['number'])
            admitted = handlers.handle_act(ctx, {'target': target, 'wait': False})
        report['admitted'] = admitted
        code, body = poll_shim_command(peer, base + '/command')
        # An accepted act is handed over once its record is on disk. As the
        # shim does, ask again meanwhile; a refused one is asked for once.
        deadline = time.monotonic() + 15
        while (admitted.get('ok') and not should_refuse and code == 200
               and body.get('command') is None and time.monotonic() < deadline):
            time.sleep(.1)
            code, body = poll_shim_command(peer, base + '/command')
        assert code == 200, body
        executing = body.get('command')
        if not admitted.get('ok'):
            assert should_refuse, report
            assert executing is None, body
            no_execution()
            return None
        assert executing is not None, (admitted, body)
        assert not ambiguous, admitted
        report['command'] = executing
        result = ns['_vnf_cmd_act']('act', dict(executing['args'], nonce=executing['nonce']))
        if result:
            push(dict(result, type='command_result', command='act'))
        if ns['_vnf_request'].obs_target is not None:
            ns['_vnf_finish_observation']()
        if should_refuse:
            no_execution()
        return p.ends[-1] if p.ends else None

    if not menu['custom']:
        ns['_vnf_original_display_menu'] = ns['_vnf_sdk_display_menu'] = native
    renderer = ns['_vnf_make_menu_wrapper'](native)
    if menu['delegated']:
        def custom(rows):
            return renderer([('Drawn ' + label if action is not None else label, action)
                             for label, action in reversed(rows)])
        result = ns['_vnf_make_menu_wrapper'](custom, public_name='menu')(items)
    else:
        result = renderer(items)
    if should_refuse:
        assert result is None
        no_execution()
    else:
        expected_action = actions[source]
        assert len(invoked) == 1 and invoked[0] is expected_action, report
        assert result == expected_action.value and p.ends == [expected_action.value], report
        raw_label = menu['rows'][source][0]
        assert report['command']['args']['expected_interaction']['display_label'] == raw_label
        finals = [row for row in receipts if not row.get('execution_pending')]
        assert finals and finals[-1].get('success') is True, receipts
        assert all(row.get('label') in (None, raw_label, selected_label) for row in receipts), receipts
    if executing is not None:
        code, transaction = agent._get('/transaction', params={'action_nonce': executing['nonce']})
        assert code == 200, transaction
        state = transaction['transaction']['transaction_state']
        assert state in (('failed', 'rejected') if should_refuse else ('applied', 'settled')), transaction
    replaced = menu['vis'] in ('before', 'after') or (menu['vis'] == 'showif' and scrape != 'none')
    assert len(requests) == 1 + int(replaced), requests
    assert len({row['interaction_owner'] for row in requests}) == 1, requests


@pytest.mark.parametrize('scrape', ['none', 'before_read', 'after_read'])
@pytest.mark.parametrize('menu', SHAPES, ids=[row['name'] for row in SHAPES])
def test_every_menu_shape_and_displayed_choice(running_bridge, tmp_path, monkeypatch, scrape, menu):
    # This matrix checks menu identity through real HTTP, not crash recovery.
    # Keep journal writes visible without racing the storage deadline on fsync.
    monkeypatch.setattr(JsonlStore, 'sync', staticmethod(lambda stream: stream.flush()))
    # Retain one owned slot until fixture teardown so per-case releases cannot
    # trigger the bridge's empty-server shutdown between independent cases.
    provision(running_bridge, 'matrix-keepalive')
    observed = menu['vis'] == 'before' or (menu['vis'] is not None and scrape == 'before_read')
    shown = visible_sources(menu, visibility_observed=observed)
    cases = [(selector, i) for i in shown for selector in ('number', 'label')]
    cases += [('label', i) for i in range(len(menu['rows'])) if i not in shown]
    cases.append(('out_of_range', None))
    for ordinal, (selector, source) in enumerate(cases):
        identity = '{}-{}-{}'.format(menu['name'], scrape, ordinal)
        peer = provision(running_bridge, identity)
        try:
            with monkeypatch.context() as patch:
                run_decision(peer, tmp_path / identity, menu, scrape, selector, source, patch)
        except AssertionError as exc:
            raise AssertionError((menu['name'], scrape, selector, source)) from exc
        finally:
            assert peer.free_slot(peer.credential.binding.slot_id)[0]
