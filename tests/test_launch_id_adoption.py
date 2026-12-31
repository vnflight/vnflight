"""The registered game is the process that holds its registering connection.

Adoption needs this launch's shim secret and a bridge-verified process: the
operating system must name the reported PID as the owner of the registering
connection. The executable's folder plays no part.
"""
import json
import os
import socket
import subprocess
import sys
from types import SimpleNamespace

import pytest

from credential_helpers import provision, shim_request
from test_input_retirement_http import bridge  # noqa: F401 (fixture)
from test_launch_execution import LaunchSession
from vnflight import launch_execution as execution, process_ownership as ownership
from vnflight.credentials import CredentialError
from vnflight.launch_isolation import plan_launch
from vnflight.process_ownership import (
    ConnectionNotListed, process_started_at, read_owned_process, tcp_connection_owned_by)
from vnflight.shim_schema import SHIM_PROTOCOL_VERSION


def _status(process, verified=True, registered_at=None):
    return dict(game_pid=process['pid'], game_process=process, process_verified=verified,
                registered_at=process_started_at(process) + 5 if registered_at is None else registered_at)


def test_plan_records_no_folder_adoption_rule(tmp_path):
    sdk, project = tmp_path / 'sdk', tmp_path / 'project'
    (sdk / 'renpy').mkdir(parents=True)
    (project / 'game').mkdir(parents=True)
    (sdk / 'renpy.exe').touch()
    plan = plan_launch('"{}" "{}"'.format(sdk / 'renpy.exe', project), install_root=project)
    assert 'adoption_roots' not in plan
    assert plan['census_scopes']  # Recovery still distinguishes a surviving game.


@pytest.mark.parametrize('verified', [None, False])
def test_unverified_registration_is_refused_with_its_remedy(tmp_path, monkeypatch, verified):
    session = LaunchSession(tmp_path / 'one.json', 'one')
    captured = dict(pid=1111, created_at=100.0, executable='/sdk/renpy.sh')
    session.document['reservations']['one']['process'] = captured
    monkeypatch.setattr(execution, 'owned_process_state', lambda record: 'alive')
    # Even the captured launcher itself needs the bridge's verification.
    with pytest.raises(CredentialError, match='did not verify.*no process adopted.*Restart the bridge'):
        execution.registered_plan_process(session, 'one', _status(captured, verified))


def test_reused_pid_never_matches(tmp_path):
    session = LaunchSession(tmp_path / 'one.json', 'one')
    live = read_owned_process(os.getpid())
    # A process started after the registration cannot be the registered one.
    with pytest.raises(CredentialError, match='uncertain'):
        execution.registered_plan_process(session, 'one',
            _status(live, registered_at=process_started_at(live) - 1))
    # The registered incarnation exited and its PID was reused: the live
    # process does not match the recorded start, so nothing alive is adopted.
    earlier = dict(live, created_at=live['created_at'] - 60)
    if 'linux_start_ticks' in earlier:
        earlier['linux_start_ticks'] -= 1
    assert execution.registered_plan_process(session, 'one', _status(earlier)) == (earlier, 'dead')


def _connected_pair(family=socket.AF_INET, host='127.0.0.1'):
    server = socket.socket(family)
    server.bind((host, 0))
    server.listen()
    client = socket.create_connection(server.getsockname()[:2])
    accepted, peer = server.accept()
    return server, client, accepted, peer


@pytest.mark.skipif(os.name != 'nt' and not sys.platform.startswith('linux'), reason='Windows and Linux only')
@pytest.mark.parametrize('family,host', [(socket.AF_INET, '127.0.0.1'), (socket.AF_INET6, '::1')])
def test_connection_owner_comes_from_the_operating_system(family, host):
    try:
        sockets = _connected_pair(family, host)
    except OSError:
        pytest.skip('loopback family unavailable')
    server, client, accepted, peer = sockets
    other = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
    try:
        assert tcp_connection_owned_by(os.getpid(), peer, accepted.getsockname()) is True
        assert tcp_connection_owned_by(other.pid, peer, accepted.getsockname()) is False
        with pytest.raises(ConnectionNotListed):  # A connection that does not exist names no owner.
            tcp_connection_owned_by(os.getpid(), (host, 1), accepted.getsockname())
    finally:
        other.kill()
        other.wait(timeout=30)
        for item in (client, accepted, server):
            item.close()


def test_unsupported_platform_fails_closed(monkeypatch):
    monkeypatch.setattr(ownership, 'os', SimpleNamespace(name='posix'))
    monkeypatch.setattr(ownership, 'Path', lambda path: type('P', (), {'exists': lambda self: False})())
    with pytest.raises(OSError, match='Windows and Linux only'):
        tcp_connection_owned_by(1234, ('127.0.0.1', 50000), ('127.0.0.1', 8385))


def test_linux_tables_parse_ipv4_and_ipv6_loopback(monkeypatch):
    header = '  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n'
    tables = {
        '/proc/net/tcp': header +
            '   0: 0100007F:20C1 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000 0 111 1\n'
            '   1: 0100007F:C350 0100007F:20C1 01 00000000:00000000 00:00000000 00000000  1000 0 222 1\n'
            '   2: 0100007F:20C1 0100007F:C350 01 00000000:00000000 00:00000000 00000000  1000 0 333 1\n',
        '/proc/net/tcp6': header +
            '   0: 00000000000000000000000001000000:C351 00000000000000000000000001000000:20C1 01 '
            '00000000:00000000 00:00000000 00000000  1000 0 444 1\n'}
    class FakePath:
        def __init__(self, path):
            self.path = path
        def read_text(self):
            return tables[self.path]
    if sys.byteorder != 'little':
        pytest.skip('fixture tables are little-endian')
    monkeypatch.setattr(ownership, 'Path', FakePath)
    assert ownership._linux_tcp_inode(*map(ownership._loopback_endpoint, (
        ('127.0.0.1', 0xC350), ('127.0.0.1', 0x20C1)))) == 222
    assert ownership._linux_tcp_inode(*map(ownership._loopback_endpoint, (
        ('::1', 0xC351), ('::1', 0x20C1)))) == 444
    with pytest.raises(OSError, match='not found'):
        ownership._linux_tcp_inode(*map(ownership._loopback_endpoint, (
            ('127.0.0.1', 0xC352), ('127.0.0.1', 0x20C1))))


def test_windows_table_ignores_a_closed_connection_listed_with_pid_zero(monkeypatch):
    import ctypes
    import struct

    def row(local_port, remote_port, pid, state=5):
        # MIB_TCPROW_OWNER_PID: ports in network byte order in the low word.
        return (struct.pack('<I', state) + bytes([127, 0, 0, 1]) + struct.pack('>H', local_port) + bytes(2)
                + bytes([127, 0, 0, 1]) + struct.pack('>H', remote_port) + bytes(2) + struct.pack('<I', pid))

    table = []

    def get_table(buffer, size, order, family, table_class, reserved):
        data = struct.pack('<I', len(table)) + b''.join(table)
        if buffer is None or size.value < len(data):
            size.value = len(data)
            return 122
        ctypes.memmove(buffer, data, len(data))
        return 0

    if sys.byteorder != 'little':
        pytest.skip('fixture table is little-endian')
    # The fixture packs Windows DWORDs. On 64-bit Unix wintypes.DWORD
    # follows the host long width and would misread the count and row stride.
    from ctypes import wintypes
    monkeypatch.setattr(wintypes, "DWORD", ctypes.c_uint32)
    library = SimpleNamespace(GetExtendedTcpTable=get_table)
    fake = SimpleNamespace(**{name: getattr(ctypes, name) for name in dir(ctypes) if not name.startswith('__')})
    fake.WinDLL, fake.byref = (lambda name: library), (lambda value: value)
    monkeypatch.setattr(ownership, 'ctypes', fake)
    client, server = map(ownership._loopback_endpoint, (('127.0.0.1', 50000), ('127.0.0.1', 8385)))
    table[:] = [row(50000, 8385, 0, state=11)]  # TIME_WAIT: the registering peer closed.
    with pytest.raises(ConnectionNotListed):
        ownership._windows_tcp_owner(client, server)
    table[:] = [row(50000, 8385, 0, state=11), row(50000, 8385, 4321), row(8385, 50000, 99)]
    assert ownership._windows_tcp_owner(client, server) == 4321


# A real game process registers itself; a wrapper elsewhere on disk started it.
CHILD = r'''import json, os, sys, urllib.request
body = json.dumps(dict(game_id=os.environ['FIXTURE_GAME_ID'], game_pid=os.getpid(),
    launch_id=os.environ['VNFLIGHT_LAUNCH_ID'], shim_instance=os.environ['FIXTURE_SHIM_INSTANCE'],
    shim_protocol_version=int(os.environ['FIXTURE_PROTOCOL']))).encode()
request = urllib.request.Request(os.environ['VNFLIGHT_BRIDGE_URL'] + '/slots/assign', data=body, headers={
    'Content-Type': 'application/json', 'X-VNFlight-Shim-Token': os.environ['VNFLIGHT_SHIM_TOKEN'],
    'X-VNFlight-Shim-Protocol': os.environ['FIXTURE_PROTOCOL']})
try:
    code = urllib.request.urlopen(request, timeout=10).status
except urllib.error.HTTPError as exc:
    code = exc.code
print(json.dumps(dict(pid=os.getpid(), code=code)), flush=True)
sys.stdin.readline()
'''
WRAPPER = r'''import subprocess, sys
child = subprocess.Popen([sys.executable, '-B', sys.argv[1]], stdin=sys.stdin)
sys.exit(child.wait())
'''


def _wrapped_game(tmp_path, peer, name):
    wrappers, game = tmp_path / 'elsewhere' / name, tmp_path / 'sdk' / name
    wrappers.mkdir(parents=True)
    game.mkdir(parents=True)
    (wrappers / 'wrapper.py').write_text(WRAPPER, encoding='utf-8')
    (game / 'game.py').write_text(CHILD, encoding='utf-8')
    binding = peer.credential.binding
    env = dict(os.environ, VNFLIGHT_LAUNCH_ID=binding.game_launch_id, VNFLIGHT_BRIDGE_URL=peer.bridge_url,
               VNFLIGHT_SHIM_TOKEN=peer.fixture_shim_token, FIXTURE_GAME_ID=peer.fixture_game_id,
               FIXTURE_SHIM_INSTANCE=peer.fixture_shim_instance, FIXTURE_PROTOCOL=str(SHIM_PROTOCOL_VERSION))
    wrapper = subprocess.Popen([sys.executable, '-B', str(wrappers / 'wrapper.py'), str(game / 'game.py')],
        env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    return wrapper, read_owned_process(wrapper.pid)


def _adopt(peer, tmp_path, launcher):
    identity = peer.credential.binding.game_launch_id
    code, status = peer._request('GET', peer.bridge_url + '/reservations/' + identity)
    assert code == 200 and status['state'] == 'claimed', status
    session = LaunchSession(tmp_path / (identity + '.json'), identity)
    session.document['reservations'][identity]['process'] = launcher
    return execution.registered_plan_process(session, identity, status)


@pytest.mark.skipif(os.name != 'nt' and not sys.platform.startswith('linux'), reason='Windows and Linux only')
@pytest.mark.real_connection_owner
def test_parallel_wrapped_games_outside_the_sdk_are_each_adopted(bridge, tmp_path):
    peers = [provision(bridge, 'wrapped-' + str(n), claim=False) for n in range(2)]
    games = [_wrapped_game(tmp_path, peer, str(n)) for n, peer in enumerate(peers)]
    try:
        reports = [json.loads(wrapper.stdout.readline()) for wrapper, _ in games]
        assert [report['code'] for report in reports] == [200, 200]
        for peer, (wrapper, launcher), report in zip(peers, games, reports):
            assert report['pid'] != wrapper.pid  # The game is the wrapper's child.
            adopted, state = _adopt(peer, tmp_path, launcher)
            assert state == 'alive' and adopted['pid'] == report['pid']
    finally:
        for wrapper, _ in games:
            wrapper.communicate('\n', timeout=10)


@pytest.mark.real_connection_owner
def test_a_registration_naming_another_process_is_refused(bridge, tmp_path):
    peer = provision(bridge, 'foreign', claim=False)
    other = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
    try:
        code, refused = shim_request(peer, 'POST', peer.bridge_url + '/slots/assign', dict(
            game_id=peer.fixture_game_id, game_pid=other.pid, launch_id=peer.credential.binding.game_launch_id,
            shim_instance=peer.fixture_shim_instance, shim_protocol_version=SHIM_PROTOCOL_VERSION))
        assert code == 403 and refused['error'] == 'registration_process_unverified', refused
        code, status = peer._request('GET', peer.bridge_url + '/reservations/' + peer.credential.binding.game_launch_id)
        assert code == 200 and status['state'] != 'claimed'
        assert other.poll() is None
    finally:
        other.kill()
        other.wait(timeout=30)


@pytest.mark.real_connection_owner
def test_an_undeterminable_owner_refuses_registration(bridge, monkeypatch):
    peer = provision(bridge, 'unknown-owner', claim=False)
    def unavailable(pid, client, server):
        raise OSError('lookup denied')
    monkeypatch.setattr(bridge.slots, 'connection_owned_by', unavailable)
    code, refused = shim_request(peer, 'POST', peer.bridge_url + '/slots/assign', dict(
        game_id=peer.fixture_game_id, game_pid=os.getpid(), launch_id=peer.credential.binding.game_launch_id,
        shim_instance=peer.fixture_shim_instance, shim_protocol_version=SHIM_PROTOCOL_VERSION))
    assert code == 403 and refused['error'] == 'registration_process_unverified', refused
    assert 'could not determine' in refused['remediation'] and 'lookup denied' in refused['remediation']


@pytest.mark.real_connection_owner
def test_a_closed_registering_connection_is_retryable_not_a_refusal(bridge, monkeypatch):
    peer = provision(bridge, 'closed-connection', claim=False)
    def closed(pid, client, server):
        raise ConnectionNotListed('Registering connection not found in the TCP table')
    monkeypatch.setattr(bridge.slots, 'connection_owned_by', closed)
    code, refused = shim_request(peer, 'POST', peer.bridge_url + '/slots/assign', dict(
        game_id=peer.fixture_game_id, game_pid=os.getpid(), launch_id=peer.credential.binding.game_launch_id,
        shim_instance=peer.fixture_shim_instance, shim_protocol_version=SHIM_PROTOCOL_VERSION))
    assert code == 409 and refused['error'] == 'registration_connection_closed', refused
    from vnflight.shim_schema import BRIDGE_ERROR_CLASSES
    assert BRIDGE_ERROR_CLASSES['registration_connection_closed'] == 'retry'
