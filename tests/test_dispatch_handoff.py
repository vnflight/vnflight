"""Preparing a command delivery is not proof that the shim received it."""
import json
import threading
import time
import shutil
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler

import pytest

from credential_helpers import provision
from test_session_runtime import running_bridge
from vnflight.bridge import GameState
from vnflight.jsonl_store import JsonlStore
from vnflight.reservations import Busy
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION


def shim_poll(client):
    request = Request(client._url('/command'), headers={
        'X-VNFlight-Shim-Token': client.fixture_shim_token,
        'X-VNFlight-Shim-Protocol': str(SHIM_PROTOCOL_VERSION)})
    try:
        response = build_opener(ProxyHandler({})).open(request, timeout=4)
    except HTTPError as error:
        response = error
    with response:
        return response.code, json.load(response)


def two_acts(server, *, settled=False):
    client = provision(server, 'owned-handoff')
    state = server.slots.get(client.credential.binding.slot_id)
    assert state.submit_command_with_ack(dict(name='act', nonce='old', args={'index': 1}, reset_generation=0))[0]
    assert shim_poll(client)[1]['command']['nonce'] == 'old'
    state.push_event(dict(type='command_result', command='act', nonce='old', success=True,
                         resolved_as='choice', interaction_type='choice'))
    with state._lock:
        old = state._act_transactions['old']
        assert old['transaction_state'] == 'applied'
        # Reach the existing idle-admission state without a wall-clock sleep.
        old.update(gate_released=True, gate_released_at=time.time(), gate_released_by='idle_ttl_live_shim')
        if settled:
            state._settle_transaction_locked(old)
    if settled:
        state._persist_transaction_snapshot(dict(old))
    assert state.submit_command_with_ack(dict(name='act', nonce='next', args={'index': 1}, reset_generation=0))[0]
    assert state._active_action_nonce == (None if settled else 'old')
    return client, state


@pytest.mark.parametrize('settled', [False, True])
def test_delayed_dispatch_never_settles_or_steals_output_from_the_previous_act(running_bridge, monkeypatch, settled):
    client, state = two_acts(running_bridge, settled=settled)
    entered, release = threading.Event(), threading.Event()
    original = JsonlStore.sync
    def stalled(stream):
        if str(stream.name) == state._transaction_log_path:
            entered.set()
            assert release.wait(8)
        return original(stream)
    monkeypatch.setattr(JsonlStore, 'sync', stalled)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(shim_poll, client)
            try:
                assert entered.wait(2)
                with state._lock:
                    during = (state._act_transactions['old']['transaction_state'],
                              state._active_action_nonce, state._last_settled_action_nonce)
                code, reply = pending.result(timeout=4)
                with state._lock:
                    after = (state._act_transactions['old']['transaction_state'],
                             state._active_action_nonce, state._last_settled_action_nonce)
                with state._durability.batch():
                    state.push_event(dict(type='narration', text='Tail before the next act was served'))
            finally:
                release.set()
    finally:
        release.set()
    state._durability.barrier(3)
    assert code == 503, reply
    expected = ('settled', None, 'old') if settled else ('applied', 'old', None)
    assert during == after == expected
    with state._lock:
        assert state._act_transactions['next']['dispatched'] is False
        assert any(event.get('text') == 'Tail before the next act was served'
                   for event in state._act_transactions['old']['events'])
        assert not any(event.get('text') == 'Tail before the next act was served'
                       for event in state._act_transactions['next']['events'])
    code, reply = shim_poll(client)
    assert code == 200 and reply['command']['nonce'] == 'next'
    assert state._act_transactions['old']['transaction_state'] == 'settled'
    assert state._active_action_nonce == 'next'


def test_load_during_dispatch_write_cannot_deliver_the_retired_command(running_bridge, monkeypatch):
    client, state = two_acts(running_bridge)
    entered, release = threading.Event(), threading.Event()
    original = JsonlStore.sync

    def stalled(stream):
        if str(stream.name) == state._transaction_log_path:
            entered.set()
            assert release.wait(8)
        return original(stream)

    monkeypatch.setattr(JsonlStore, 'sync', stalled)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(shim_poll, client)
        try:
            assert entered.wait(2)
            with state._durability.batch():
                state.push_event(dict(type='game_resumed', reason='load', restore_id='owned-load'))
        finally:
            release.set()
        code, reply = pending.result(timeout=4)
    state._durability.barrier(3)
    assert code == 200 and reply['command'] is None
    assert state._act_transactions['next']['transaction_state'] == 'failed'
    assert state._act_transactions['old'].get('settled_by') != 'superseded_by_next_act'


def test_restart_between_preparation_and_handoff_does_not_invent_a_settlement(running_bridge, tmp_path):
    _, state = two_acts(running_bridge)
    with state._durability.batch() as ticket:
        assert state.consume_command(defer_handoff=True)['nonce'] == 'next'
    ticket.wait(3)
    assert state._act_transactions['old']['transaction_state'] == 'applied'
    assert state._active_action_nonce == 'old'
    journal = tmp_path / 'crash.jsonl'
    shutil.copyfile(state._transaction_log_path, journal)
    recovered = GameState()
    recovered._transaction_log_path = str(journal)
    recovered._load_transaction_journal()
    # A crash cannot prove whether the prepared HTTP reply was delivered.
    assert recovered._act_transactions['next']['dispatched'] is True
    assert recovered._act_transactions['old']['transaction_state'] == 'applied'
    # The replacement bridge has a new timeline identity. Existing policy
    # refuses that old execution lease rather than dispatching it anew.
    assert recovered.consume_command() is None
    assert recovered._act_transactions['next']['transaction_state'] == 'failed'
    assert recovered._act_transactions['next']['outcome_unconfirmed'] is True
    assert recovered._act_transactions['old']['transaction_state'] == 'applied'


def test_handoff_does_not_add_a_second_dispatch_wait_but_settlement_reads_are_durable(running_bridge, monkeypatch):
    client, state = two_acts(running_bridge)
    entered, release = threading.Event(), threading.Event()
    original = state._persist_transaction

    def stalled(record):
        if record.get('action_nonce') == 'old' and record.get('transaction_state') == 'settled':
            entered.set()
            assert release.wait(8)
        return original(record)

    monkeypatch.setattr(state, '_persist_transaction', stalled)
    try:
        code, reply = shim_poll(client)
        assert code == 200 and reply['command']['nonce'] == 'next'
        assert entered.wait(2)
        assert state._active_action_nonce == 'next'
        with pytest.raises(Busy):
            state.get_action_transaction('old', independent=True)
    finally:
        release.set()
    state._durability.barrier(3)
    assert state.get_action_transaction('old', independent=True)['transaction_state'] == 'settled'
