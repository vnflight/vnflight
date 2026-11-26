"""A restarted MCP reader drains the gap, including parked/scoped narration."""
from copy import deepcopy
from types import SimpleNamespace as NS

import pytest

from credential_helpers import provision
from test_input_retirement_http import bridge, shim
from vnflight.client import BridgeClient
from vnflight.credentials import Credential, CredentialBinding
from vnflight.handlers import HandlerContext, handle_tool
from vnflight.reader_continuation import attach_reader, ReaderContinuation
from vnflight.presentation_lane import run_public_tool


def row(seq, text, **extra):
    return dict(type='narration', _seq=seq, text=text, **extra)


def context(tmp_path, state, *, session='agent', slot=1, game='game-a', bridge_id='bridge-a'):
    credential = Credential('slot', CredentialBinding('http://127.0.0.1:9600',
                            bridge_id, game, slot), 'private-fixture-token')
    client = BridgeClient(credential.binding.bridge_url, credential=credential)
    client.session_runtime = NS(path=tmp_path / (session + '.json'))
    client.see_visuals = state.get('see_visuals') is True
    def get(path, params=None, **kw):
        assert path == '/state'
        data = deepcopy(state)
        since = int((params or {}).get('since', 0))
        data['transcript'] = [r for r in data['transcript'] if r['_seq'] > since]
        return 200, data
    client._get = get
    return HandlerContext(client)


def state_with(*rows):
    return dict(instance_id='stream-a', reset_generation=0, status='running',
                event_counter=max((r['_seq'] for r in rows), default=0),
                transcript=list(rows), transcript_floor=1, see_visuals=True)


def reply(ctx):
    # Use the real polling and final public lane checkpoint, without game pacing.
    return run_public_tool(ctx, 'wait', {},
        lambda ctx, _: {'story': ctx.client.poll(timeout=0)})['story']


def test_visual_reader_restart_reads_gap_once(tmp_path):
    state = state_with(row(1, 'Already read.'))
    first = context(tmp_path, state)
    attach_reader(first)
    assert reply(first) == []
    state.update(transcript=[row(1, 'Already read.'), row(2, 'During restart.')], event_counter=2)
    second = context(tmp_path, state)
    attach_reader(second)
    assert second.client.cursor == 1
    assert [r['text'] for r in reply(second)] == ['During restart.']
    third = context(tmp_path, state)
    attach_reader(third)
    assert reply(third) == []
    saved = (tmp_path / 'agent.reader.json').read_text()
    assert 'private-fixture-token' not in saved
    assert third.client.see_visuals


def test_held_rows_and_scoped_receipts_survive_together(tmp_path):
    state = state_with(row(1, 'Seen.'), row(2, 'Held.', action_id=4),
                       row(3, 'Already delivered by act.', action_id=4), row(4, 'New.'))
    first = context(tmp_path, state)
    first.client.instance_id = 'stream-a'
    first.client._instance_reset_generation = 0
    first.client.cursor = 2
    first.client._hold_events([state['transcript'][1]])
    first.client._record_delivered_action_events([(4, 2), (4, 3)], reset_generation=0)
    first.reader_continuation = ReaderContinuation()
    first.reader_continuation.save(first)
    second = context(tmp_path, state)
    attach_reader(second)
    assert [r['text'] for r in reply(second)] == ['Held.']
    assert [r['text'] for r in reply(second)] == ['New.']


def test_external_load_keeps_history_but_abandons_old_story(tmp_path):
    state = state_with(row(1, 'Seen.'))
    first = context(tmp_path, state)
    attach_reader(first)
    reply(first)
    state.update(reset_generation=1, event_counter=5,
        timeline_boundary=dict(instance_id='stream-a', reset_generation=1, boundary_seq=4),
        transcript=[row(1, 'Seen.'), row(2, 'Abandoned.'),
            dict(type='ending', _seq=3, basis='adapter'),
            dict(type='game_loaded', _seq=4), row(5, 'Restored.')])
    second = context(tmp_path, state)
    attach_reader(second)
    result = reply(second)
    # The abandoned unread line is reported, not dropped silently.
    notices = [r for r in result if r.get('event_gap')]
    assert len(notices) == 1 and '1 unread line(s) from before the load' in notices[0]['text']
    assert [r['_seq'] for r in result if not r.get('event_gap')] == [3, 4, 5]


def test_new_stream_and_retention_gap_use_existing_policy(tmp_path):
    state = state_with(row(1, 'Seen.'))
    first = context(tmp_path, state)
    attach_reader(first)
    reply(first)
    state.update(transcript=[row(5, 'Retained.')], event_counter=5, transcript_floor=5,
                 transcript_floor_reason='trim')
    second = context(tmp_path, state)
    attach_reader(second)
    result = reply(second)
    assert result[0]['event_gap'] and result[0]['gap_from'] == 2
    assert result[-1]['text'] == 'Retained.'
    state.update(instance_id='stream-b', transcript=[row(1, 'Replacement.')],
                 event_counter=1, transcript_floor=1)
    third = context(tmp_path, state)
    attach_reader(third)
    assert [r['text'] for r in reply(third)] == ['Replacement.']


@pytest.mark.parametrize('change', [dict(session='other'), dict(slot=2),
    dict(game='game-b'), dict(bridge_id='bridge-b')])
def test_new_reader_does_not_inherit_another_attachment(tmp_path, change):
    state = state_with(row(1, 'Seen.'))
    first = context(tmp_path, state)
    attach_reader(first)
    reply(first)
    state.update(transcript=[row(2, 'Before new attachment.')], event_counter=2)
    other = context(tmp_path, state, **change)
    attach_reader(other)
    assert reply(other) == []


def test_private_probe_neither_restores_nor_writes_agent_position(tmp_path, monkeypatch):
    state = state_with(row(1, 'Seen.'))
    first = context(tmp_path, state)
    attach_reader(first)
    reply(first)
    path = tmp_path / 'agent.reader.json'
    original = path.read_bytes()
    state.update(transcript=[row(2, 'Waiting for agent.')], event_counter=2)
    monkeypatch.setenv('VNFLIGHT_MCP_PRIVATE_PREFLIGHT', '1')
    probe = context(tmp_path, state)
    attach_reader(probe)
    assert reply(probe) == []
    assert path.read_bytes() == original
    monkeypatch.delenv('VNFLIGHT_MCP_PRIVATE_PREFLIGHT')
    actual = context(tmp_path, state)
    attach_reader(actual)
    assert [r['text'] for r in reply(actual)] == ['Waiting for agent.']


def test_overlay_pending_and_occurrence_ledgers_roundtrip(tmp_path):
    state = state_with(row(1, 'Seen.'))
    first = context(tmp_path, state)
    attach_reader(first)
    first.overlay.pending_deliveries = [{'id': 7, 'text': 'Parked terminal output.',
        '_durable_receipt': ('source', '5', 0), '_recovered_occurrence': (5, 'Parked', 0)}]
    first.overlay.provisional_deliveries = [{'id': 8, 'text': 'Ahead.', 'screen_key': ('terminal',)}]
    first.overlay.delivery_serial = 7
    first.overlay.durable_receipts = {('stream-a', 'terminal', 5): None}
    first.overlay.rendered_screen_event_receipts = {('stream-a', 'terminal', 4): ('Read.',)}
    first.overlay.transcript_rescued_seqs = {3, 4}
    first.overlay.ordinary_screen_presentation_receipt = ('screen', ('Nested.',))
    first.reader_continuation.save(first)
    second = context(tmp_path, state)
    attach_reader(second)
    for name in first.overlay.__dataclass_fields__:
        if name != 'lock':
            assert getattr(second.overlay, name) == getattr(first.overlay, name), name


def test_failed_or_superseded_call_does_not_checkpoint(tmp_path):
    state = state_with(row(1, 'Seen.'))
    ctx = context(tmp_path, state)
    attach_reader(ctx)
    reply(ctx)
    path = tmp_path / 'agent.reader.json'
    original = path.read_bytes()
    def broken(ctx, _):
        ctx.client.cursor = 10
        raise RuntimeError('Aborted assembly')
    with pytest.raises(RuntimeError):
        run_public_tool(ctx, 'wait', {}, broken)
    assert path.read_bytes() == original
    def superseded(ctx, _):
        ctx.client.cursor = 11
        ctx._presentation_lane_epoch += 1
        return {}
    run_public_tool(ctx, 'wait', {}, superseded)
    assert path.read_bytes() == original


def test_corrupt_checkpoint_attaches_at_current_state(tmp_path):
    (tmp_path / 'agent.reader.json').write_text('{broken')
    ctx = context(tmp_path, state_with(row(1, 'Retained.')))
    attach_reader(ctx)
    assert reply(ctx) == []


def test_http_wait_after_restart_returns_narration_before_current_menu(bridge, tmp_path):
    peer = provision(bridge, 'owned-reader-restart')
    runtime = NS(path=tmp_path / 'reader.json')
    def make():
        c = BridgeClient(peer.bridge_url, credential=peer.credential)
        c.session_runtime = runtime
        ctx = HandlerContext(c)
        attach_reader(ctx)
        return ctx
    def send(event):
        assert shim(peer, 'POST', 'event', event)[0] == 200
    send(dict(type='game_state', see_visuals=True, interactions=[]))
    send(dict(type='narration', text='Old synthetic narration.'))
    send(dict(type='choice_request', id='first', choices=['Left', 'Right']))
    first = make()
    first.reader_continuation.save(first)
    send(dict(type='narration', text='Narration produced during MCP restart.'))
    send(dict(type='choice_request', id='second', choices=['Stay', 'Go']))
    second = make()
    result = handle_tool(second, 'wait', {'timeout': .1})
    assert 'Narration produced during MCP restart.' in result['text']
    assert 'Old synthetic narration.' not in result['text']
    third = make()
    result = handle_tool(third, 'wait', {'timeout': .1})
    assert 'Narration produced during MCP restart.' not in result['text']


def test_registered_mcp_server_restarts_keep_narration(bridge, tmp_path, monkeypatch):
    from vnflight import mcp
    from test_mcp_capabilities import _capture_tool_arguments
    peer = provision(bridge, 'owned-mcp-restart')
    runtime = NS(path=tmp_path / 'agent.json', credentials=NS(launcher=None),
                 binding=peer.credential.binding,
                 document={'active_reservation': peer.credential.binding.game_launch_id})
    clients = []
    def new_client(*args, **kw):
        client = BridgeClient(peer.bridge_url, credential=peer.credential)
        client.session_runtime = runtime
        clients.append(client)
        return client
    runtime.client = new_client
    monkeypatch.setattr(mcp, 'open_session', lambda **kw: runtime)
    def send(event):
        assert shim(peer, 'POST', 'event', event)[0] == 200
    def restart():
        capture = _capture_tool_arguments(monkeypatch, mcp, 'wait', {'timeout': .1},
            on_dispatch=handle_tool, return_capture=True, server_options={'slot': 1})
        return '\n'.join(x.text for x in capture['result'].content if x.type == 'text')
    send(dict(type='game_state', see_visuals=True, interactions=[]))
    send(dict(type='choice_request', id='first', choices=['Left', 'Right']))
    restart()
    send(dict(type='narration', text='The synthetic door opened during restart.'))
    send(dict(type='choice_request', id='second', choices=['Stay', 'Go']))
    result = restart()
    assert result.count('The synthetic door opened during restart.') == 1
    assert 'The synthetic door opened during restart.' not in restart()
    assert len({id(c) for c in clients}) == 3


def test_disk_failure_preserves_previous_position(tmp_path, monkeypatch):
    from vnflight import reader_continuation
    state = state_with(row(1, 'Seen.'))
    first = context(tmp_path, state)
    attach_reader(first)
    reply(first)
    original = (tmp_path / 'agent.reader.json').read_bytes()
    def fail(*a, **kw):
        raise OSError('Disk unavailable')
    monkeypatch.setattr(reader_continuation, 'write_private_document', fail)
    state.update(transcript=[row(2, 'Current reply.')], event_counter=2)
    assert [r['text'] for r in reply(first)] == ['Current reply.']
    assert (tmp_path / 'agent.reader.json').read_bytes() == original
    second = context(tmp_path, state)
    attach_reader(second)
    assert second.client.cursor == 1
