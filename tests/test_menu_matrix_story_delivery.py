"""Exercise the matrix's real public reads across an actual HTTP timeout."""
import threading
import time
from urllib.parse import urlsplit

import pytest

from credential_helpers import provision
from test_input_retirement_http import bridge, shim
from test_menu_decision_matrix_http import read_after_story
from vnflight import handlers
from vnflight.bridge import BridgeHandler


@pytest.mark.parametrize('withheld', [False, True], ids=['one_timeout', 'withheld'])
def test_matrix_read_keeps_fence_until_real_http_delivery(bridge, monkeypatch, withheld):
    client = provision(bridge, 'owned-matrix-delivery')
    ctx = handlers.HandlerContext(client, output_format='json')
    lines = ['First owned question.', 'Second owned qualification.']
    for line in lines:
        assert shim(client, 'POST', 'event', dict(type='narration', text=line))[0] == 200
    assert shim(client, 'POST', 'request', dict(type='choice_request', id='current',
        choices=['Continue', 'Inspect']))[0] == 200
    initial_cursor = client.cursor
    original_get = BridgeHandler.do_GET
    original_wait, original_state = handlers.handle_wait, handlers.handle_state
    gates, waits, states, reads = [], [], [], []
    active = None

    def delayed_get(handler):
        gate = active
        if (handler.server is bridge and gate is not None
                and urlsplit(handler.path).path.endswith('/state')
                and not gate['entered'].is_set()):
            gate['thread'] = threading.current_thread()
            gate['entered'].set()
            try:
                # The caller releases this only after its real HTTP timeout.
                # A hard bound also releases it if an assertion fails first.
                gate['released'].wait(3)
                return original_get(handler)
            finally:
                gate['finished'].set()
        return original_get(handler)

    def wait(context, params):
        nonlocal active
        gate = None
        if withheld or not waits:
            gate = dict(entered=threading.Event(), released=threading.Event(),
                        finished=threading.Event())
            gates.append(gate)
            active = gate
        before = client.cursor
        try:
            response = original_wait(context, params)
            reads.append(dict(before=before, after=client.cursor,
                              error=client.poll_error))
            waits.append(response)
            return response
        finally:
            active = None
            if gate is not None:
                gate['released'].set()
                assert gate['entered'].is_set(), 'The real /state request must hit the gate.'
                assert gate['finished'].wait(3)

    def state(context, params):
        response = original_state(context, params)
        states.append(response)
        if response.get('unread_story'):
            assert not response.get('controls') and not response.get('pending')
        return response

    monkeypatch.setattr(BridgeHandler, 'do_GET', delayed_get)
    monkeypatch.setattr(handlers, 'handle_wait', wait)
    monkeypatch.setattr(handlers, 'handle_state', state)
    started = time.monotonic()
    try:
        if withheld:
            with pytest.raises(AssertionError, match='Story delivery deadline expired'):
                read_after_story(ctx, timeout=.65)
            assert time.monotonic() - started < 2
            assert len(waits) >= 2
            assert client.cursor == initial_cursor
            assert all(s.get('unread_story') for s in states)
            assert all(not s.get('controls') for s in states)
        else:
            current = read_after_story(ctx)
            assert len(waits) >= 2
            assert states[0]['unread_story'] and states[1]['unread_story']
            assert not current.get('unread_story') and current.get('pending')
            assert [r['label'] for r in current['controls']] == ['Continue', 'Inspect']
            assert current is states[-1]
            story = '\n'.join(handlers.render_tool_result_text(r) for r in waits)
            assert all(story.count(line) == 1 for line in lines)
            assert story.index(lines[0]) < story.index(lines[1])
            assert client.presented_decision['request_id'] == 'current'
        assert reads[0]['error'] and reads[0]['before'] == reads[0]['after'] == initial_cursor
        assert not waits[0].get('error')
        assert shim(client, 'GET', 'command')[1].get('command') is None
    finally:
        for gate in gates:
            gate['released'].set()
            if gate['entered'].is_set():
                assert gate['finished'].wait(3)
                gate['thread'].join(timeout=3)
                assert not gate['thread'].is_alive()


def test_matrix_ready_state_does_not_wait(bridge, monkeypatch):
    client = provision(bridge, 'owned-matrix-ready')
    ctx = handlers.HandlerContext(client)
    assert shim(client, 'POST', 'request', dict(type='choice_request', id='ready',
        choices=['Continue']))[0] == 200

    def unexpected_wait(*args, **kwargs):
        pytest.fail('An already delivered decision must not consume another wait.')

    monkeypatch.setattr(handlers, 'handle_wait', unexpected_wait)
    result = read_after_story(ctx)
    assert [row['label'] for row in result['controls']] == ['Continue']
