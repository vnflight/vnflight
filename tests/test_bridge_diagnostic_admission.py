"""Untrusted connections cannot flood logs or evict authorized launch errors."""
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from credential_helpers import provision, shim_request
from test_session_runtime import running_bridge
from vnflight.bridge import BridgeHandler, _DeadlineSocketReader


def test_eviction_before_handler_setup_is_quiet_and_releases_worker(running_bridge, capsys):
    entered, release, finished = (threading.Event() for _ in range(3))
    first_thread = []
    running_bridge._header_limit = 1
    running_bridge._request_slots = threading.BoundedSemaphore(2)
    class HeldHandler(BridgeHandler):
        def setup(self):
            if not entered.is_set():
                first_thread.append(threading.get_ident())
                entered.set()
                assert release.wait(3)
            super().setup()
    original = running_bridge.process_request_thread
    def observed(*args):
        try:
            return original(*args)
        finally:
            if first_thread == [threading.get_ident()]:
                finished.set()
    running_bridge.RequestHandlerClass = HeldHandler
    running_bridge.process_request_thread = observed
    with socket.create_connection(running_bridge.server_address, timeout=2) as first:
        assert entered.wait(2)
        try:
            with socket.create_connection(running_bridge.server_address, timeout=2) as second:
                second.sendall(b'GET /status HTTP/1.1\r\nHost: localhost\r\n\r\n')
                assert b'200' in second.recv(4096)
                release.set()
                assert finished.wait(2)
        finally:
            release.set()
    assert 'Traceback' not in capsys.readouterr().err
    assert running_bridge._request_slots.acquire(timeout=2)
    running_bridge._request_slots.release()


def test_eviction_during_reader_timeout_setup_is_eof():
    with socket.socket() as connection:
        connection.close()
        assert _DeadlineSocketReader(connection, time.monotonic() + 2).readinto(bytearray(1)) == 0


@pytest.mark.parametrize('error', [RuntimeError('owned bug'), OSError('owned I/O fault')])
def test_unrelated_handler_fault_is_still_reported(running_bridge, capsys, error):
    with socket.socket() as connection:
        connection.close()
        try:
            raise error
        except Exception:
            running_bridge.handle_error(connection, ('127.0.0.1', 1))
    assert str(error) in capsys.readouterr().err


def test_unknown_tokens_cannot_displace_an_authorized_registration_error(running_bridge):
    manager = running_bridge.slots
    manager._MAX_REGISTRATION_REJECTIONS = 6
    manager._MAX_UNAUTHENTICATED_REGISTRATION_REJECTIONS = 2
    client = provision(running_bridge, 'owned', claim=False)
    url = 'http://127.0.0.1:' + str(running_bridge.server_port)
    identity = client.credential.binding.game_launch_id
    assert shim_request(client, 'POST', url + '/slots/assign', dict(
        game_id='owned', launch_id=identity, shim_instance='fixture',
        shim_protocol_version=-1, game_pid=1))[0] == 409
    query = '/registration-rejection?game_launch_id=' + identity
    before = client._request('GET', url + query)
    assert before[0] == 200
    for index in range(12):
        stranger = SimpleNamespace(fixture_shim_token='FAKE-unknown-' + str(index))
        assert shim_request(stranger, 'POST', url + '/slots/assign', dict(
            game_id='unknown', launch_id='unknown-' + str(index)))[0] == 403
    assert client._request('GET', url + query) == before
    assert len(manager._registration_rejections) <= 3
    # A stale shim can still retrieve its own recent rejection; the separate
    # small budget grants no access to the authenticated launch's diagnostic.
    code, reply = shim_request(stranger, 'GET', url +
        '/registration-rejection?game_launch_id=unknown-11')
    assert code == 200
    assert reply['registration_rejection']['reason'] == 'reservation_credential_required'
    assert '_authorized' not in reply['registration_rejection']
    assert shim_request(stranger, 'GET', url + query)[0] == 403


def test_unknown_rejections_cannot_reduce_authorized_capacity(running_bridge):
    manager = running_bridge.slots
    manager._MAX_REGISTRATION_REJECTIONS = 3
    for index in range(3):
        manager.record_registration_rejection('owned-' + str(index),
            reason='shim_protocol_mismatch', message='Owned mismatch')
    for index in range(12):
        manager.record_registration_rejection('FAKE-unknown-' + str(index),
            reason='reservation_credential_required', message='Unknown', authorized=False)
    assert len(manager._registration_rejections) == 3
    for index in range(3):
        assert manager.registration_rejection('owned-' + str(index))['message'] == 'Owned mismatch'
