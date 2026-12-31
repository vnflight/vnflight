"""Cross-launcher exclusivity, storage preflight and retained handoffs."""
import copy
import os
import subprocess
import sys
from pathlib import Path

import pytest

from vnflight import launch_execution as execution
from vnflight.credentials import CredentialError
from vnflight.launch_isolation import plan_launch
from vnflight.process_ownership import read_owned_process


class LaunchSession:
    def __init__(self, path, identity, status='pending'):
        self.path = path
        self.document = {'reservations': {identity: {'status': status}}}

    def refresh(self):
        return copy.deepcopy(self.document)

    def mutate(self, change):
        change(self.document)


@pytest.fixture
def installation(tmp_path, monkeypatch):
    monkeypatch.setattr(execution, '_install_claim_directory', lambda: tmp_path / 'claims')
    exe = tmp_path / 'Player Game' / 'game.exe'
    (exe.parent / 'game' / 'saves').mkdir(parents=True)
    exe.touch()
    player = exe.parent / 'game' / 'saves' / 'persistent'
    player.write_bytes(b'player')
    def plan(name):
        return plan_launch('"' + str(exe) + '"', save_slot=name,
            project_container=tmp_path / name, multipersistent_directory=tmp_path / name / 'mp')
    return plan


def test_plan_creates_nothing_and_spawn_observes_private_storage(installation, tmp_path):
    plan = installation('slot1')
    assert not (tmp_path / 'slot1').exists()
    session = LaunchSession(tmp_path / 'cli.json', 'one')
    calls = []
    def spawn(argv, env):
        assert session.refresh()['reservations']['one']['installation'] == plan['installation']
        assert all(Path(p).is_dir() for p in plan['storage_roots'].values())
        assert env['VNFLIGHT_SAVE_SLOT'] == 'slot1'
        assert env['RENPY_PATH_TO_SAVES'] == str(tmp_path / 'slot1' / 'primary')
        assert argv[-2:] == ['--savedir', env['RENPY_PATH_TO_SAVES']]
        calls.append(1)
        return os.getpid(), ''
    execution.execute_plan(plan, session, 'one', spawn)
    assert calls == [1]
    assert session.refresh()['reservations']['one']['launch_resources']['storage_roots'] == plan['storage_roots']
    assert (tmp_path / 'Player Game' / 'game' / 'saves' / 'persistent').read_bytes() == b'player'


@pytest.mark.parametrize('launch_through_alias', [False, True])
def test_same_session_alias_can_update_and_release_its_claim(installation, tmp_path, launch_through_alias):
    directory, alias = tmp_path / 'sessions', tmp_path / 'alias'
    directory.mkdir()
    sentinel = directory / 'session.json'
    sentinel.write_text('owned fixture', encoding='utf-8')
    if os.name == 'nt':
        result = subprocess.run(['cmd', '/c', 'mklink', '/J', str(alias), str(directory)],
                                capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr
    else:
        alias.symlink_to(directory, target_is_directory=True)
    try:
        paths = [directory / 'session.json', alias / 'session.json']
        if launch_through_alias:
            paths.reverse()
        runtime = LaunchSession(paths[0], 'owned')
        execution.execute_plan(installation('owned'), runtime, 'owned', lambda *_: (os.getpid(), ''))
        claim_path = Path(runtime.document['reservations']['owned']['launch_resources']['claim'])
        runtime.path = paths[1]
        execution._mutate_install_claim(runtime, 'owned', phase='registered')
        # Equal names and launch IDs in another session are never authority.
        runtime.path = tmp_path / 'foreign' / 'session.json'
        with pytest.raises(CredentialError, match='ownership is unconfirmed'):
            execution._mutate_install_claim(runtime, 'owned', phase='prepared')
        runtime.path = paths[1]
        execution.release_plan(runtime, 'owned', cleanup_confirmed=True)
        assert not claim_path.exists()
        assert sentinel.read_text(encoding='utf-8') == 'owned fixture'
    finally:
        # Remove only the created link, never recursively traverse its target.
        if os.name == 'nt':
            alias.rmdir()
        else:
            alias.unlink()


@pytest.mark.skipif(os.name == 'nt', reason='POSIX permission contract')
@pytest.mark.parametrize('umask', [0o022, 0o077])
def test_private_project_parent_is_private_before_materialization(tmp_path, monkeypatch, umask):
    monkeypatch.setattr(execution, '_install_claim_directory', lambda: tmp_path/'claims')
    sdk, source = tmp_path/'sdk', tmp_path/'source'
    (sdk/'renpy').mkdir(parents=True)
    (sdk/'renpy.py').touch()
    (source/'game').mkdir(parents=True)
    (source/'game/script.rpy').write_text('label start:\n    return\n', encoding='utf-8')
    plan = plan_launch('"{}" "{}"'.format(sdk/'renpy.py', source),
        save_slot='owned', project_container=tmp_path/'private',
        multipersistent_directory=tmp_path/'private/mp')
    session = LaunchSession(tmp_path/'session.json', 'one')
    original_mask = os.umask(umask)
    try:
        execution.execute_plan(plan, session, 'one', lambda *_: (None, 'test did not spawn'))
    finally:
        os.umask(original_mask)
    for path in plan['storage_roots'].values():
        assert Path(path).stat().st_mode & 0o077 == 0, path
    assert (Path(plan['copy_project'])/'.vnflight-private-project.json').is_file()


@pytest.mark.parametrize('status', ['pending', 'claimed', 'ended'])
def test_install_claim_blocks_other_session_regardless_of_first_slot_status(installation, tmp_path, status):
    first = LaunchSession(tmp_path / 'peer.json', 'peer', status)
    second = LaunchSession(tmp_path / 'cli.json', 'cli')
    execution.execute_plan(installation('peer'), first, 'peer', lambda *_: (os.getpid(), ''))
    with pytest.raises(CredentialError, match='exclusive') as rejected:
        execution.execute_plan(installation('cli'), second, 'cli', lambda *_: pytest.fail('second spawn'))
    assert str(first.path) not in str(rejected.value)
    assert 'operator' in str(rejected.value)
    assert not (tmp_path / 'cli').exists()
    execution.release_plan(first, 'peer', cleanup_confirmed=True)
    execution.execute_plan(installation('cli'), second, 'cli', lambda *_: (None, 'fixture refusal'))


def test_unknown_handoff_retains_claim_and_known_spawn_failure_releases_it(installation, tmp_path):
    first = LaunchSession(tmp_path / 'one.json', 'one')
    second = LaunchSession(tmp_path / 'two.json', 'two')
    execution.execute_plan(installation('one'), first, 'one', lambda *_: (None, 'missing executable'))
    def uncertain(*_):
        raise TimeoutError('might have started')
    with pytest.raises(TimeoutError):
        execution.execute_plan(installation('two'), second, 'two', uncertain)
    with pytest.raises(CredentialError, match='exclusive'):
        execution.execute_plan(installation('one'), first, 'one', lambda *_: pytest.fail('spawn'))


def test_native_game_identity_keeps_claim_after_launcher_exit(installation, tmp_path, monkeypatch):
    # This fixture has an empty executable and models process identity below;
    # it must not depend on unrelated live/hidden processes in the host census.
    monkeypatch.setattr(execution, 'runtime_process_state', lambda *args, **kwargs: 'dead')
    first = LaunchSession(tmp_path / 'one.json', 'one')
    second = LaunchSession(tmp_path / 'two.json', 'two')
    execution.execute_plan(installation('one'), first, 'one', lambda *_: (os.getpid(), ''))
    game = read_owned_process(os.getpid())
    execution.confirm_plan_process(first, 'one', game)
    monkeypatch.setattr(execution, 'owned_process_state', lambda _: 'alive')
    with pytest.raises(CredentialError, match='exclusive'):
        execution.execute_plan(installation('two'), second, 'two', lambda *_: pytest.fail('spawn'))
    monkeypatch.setattr(execution, 'owned_process_state', lambda _: 'dead')
    execution.execute_plan(installation('two'), second, 'two', lambda *_: (None, 'not started'))


def test_pre_spawn_failure_releases_without_calling_spawn(installation, tmp_path):
    session = LaunchSession(tmp_path / 'one.json', 'one')
    def refuse():
        raise CredentialError('preflight')
    with pytest.raises(CredentialError, match='preflight'):
        execution.execute_plan(installation('one'), session, 'one', lambda *_: pytest.fail('spawn'), before_spawn=refuse)
    execution.execute_plan(installation('one'), session, 'one', lambda *_: (None, 'not started'))


def test_install_claim_is_atomic_across_processes(tmp_path):
    import vnflight
    worker = tmp_path / 'worker.py'
    worker.write_text('''import sys, time
from pathlib import Path
from types import SimpleNamespace
from vnflight import launch_execution as e
from vnflight.credentials import CredentialError
root = Path(sys.argv[1])
identity = sys.argv[2]
e._install_claim_directory = lambda: root / 'claims'
doc = {'reservations': {identity: {}}}
runtime = SimpleNamespace(path=root / (identity + '.json'), refresh=lambda: doc,
    mutate=lambda callback: callback(doc))
(root / (identity + '.ready')).touch()
while not (root / 'go').exists(): time.sleep(.01)
plan = dict(command="fixture", handoff="environment", installation=str(root / 'game'), concurrent_safe=False, storage_roots={}, parts=[], environment={})
try:
    e.execute_plan(plan, runtime, identity, lambda *a: (None, ''))
    print('claimed')
except CredentialError:
    print('refused')
''', encoding='utf-8')
    env = dict(os.environ, PYTHONPATH=str(Path(vnflight.__file__).parent.parent))
    children = [subprocess.Popen([sys.executable, str(worker), str(tmp_path), identity],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for identity in ('cli', 'peer')]
    try:
        import time
        deadline = time.monotonic() + 10
        while len(list(tmp_path.glob('*.ready'))) < 2 and time.monotonic() < deadline:
            time.sleep(.01)
        assert len(list(tmp_path.glob('*.ready'))) == 2
        (tmp_path / 'go').touch()
        outputs = [child.communicate(timeout=15) for child in children]
        assert all(child.returncode == 0 for child in children), outputs
        assert sorted(out.strip() for out, err in outputs) == ['claimed', 'refused'], outputs
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=30)


def test_sdk_shells_can_share_code_but_not_writable_storage(tmp_path, monkeypatch):
    monkeypatch.setattr(execution, '_install_claim_directory', lambda: tmp_path / 'claims')
    source = tmp_path / 'owned'
    (source / 'game').mkdir(parents=True)
    executable = tmp_path/'renpy.exe'
    executable.touch()
    def plan(slot):
        return plan_launch('"' + str(executable) + '" "' + str(source) + '"', save_slot=slot, handoff='environment',
            project_container=tmp_path / slot, multipersistent_directory=tmp_path / slot / 'mp')
    first, second = LaunchSession(tmp_path / 'a.json', 'a'), LaunchSession(tmp_path / 'b.json', 'b')
    execution.execute_plan(plan('same'), first, 'a', lambda *_: (os.getpid(), ''))
    with pytest.raises(CredentialError, match='Save storage'):
        execution.execute_plan(plan('same'), second, 'b', lambda *_: pytest.fail('shared namespace'))
    execution.execute_plan(plan('different'), second, 'b', lambda *_: (None, 'fixture refusal'))


@pytest.mark.parametrize('boundary', ['session_write', 'claim_created'])
def test_crashed_launch_never_leaves_an_unlinked_claim(tmp_path, boundary):
    import json
    from types import SimpleNamespace
    import vnflight
    session_path = tmp_path / 'session.json'
    session_path.write_text(json.dumps({'reservations': {'crashed': {}}}))
    worker = tmp_path / 'crash.py'
    worker.write_text('''import json, os, sys
from pathlib import Path
from vnflight import launch_execution as e
root, boundary = Path(sys.argv[1]), sys.argv[2]
e._install_claim_directory = lambda: root / 'claims'
class Session:
    path = root / 'session.json'
    def refresh(self): return json.loads(self.path.read_text())
    def mutate(self, change):
        if boundary == 'session_write': os._exit(23)
        doc = self.refresh()
        change(doc)
        self.path.write_text(json.dumps(doc))
original = e._acquire_install_claim
def acquired(*args):
    result = original(*args)
    if boundary == 'claim_created': os._exit(23)
    return result
e._acquire_install_claim = acquired
plan = dict(command="fixture", handoff="environment", installation=str(root / 'game'), concurrent_safe=False, storage_roots={}, parts=[], environment={})
e.execute_plan(plan, Session(), 'crashed', lambda *a: (None, 'not spawned'))
''', encoding='utf-8')
    env = dict(os.environ, PYTHONPATH=str(Path(vnflight.__file__).parent.parent))
    result = subprocess.run([sys.executable, str(worker), str(tmp_path), boundary],
        env=env, capture_output=True, text=True, timeout=15)
    assert result.returncode == 23, result.stderr
    claims = list((tmp_path / 'claims').glob('*.json'))
    document = json.loads(session_path.read_text())
    if boundary == 'session_write':
        assert claims == [], 'No claim may outlive an intent that was never saved'
    else:
        assert len(claims) == 1
        assert document['reservations']['crashed'].get('launch_resources', {}).get('claim') == str(claims[0])
        runtime = SimpleNamespace(path=session_path, refresh=lambda: json.loads(session_path.read_text()),
                                  mutate=lambda change: None)
        execution.release_plan(runtime, 'crashed')
        assert not claims[0].exists(), 'The saved session must be able to clean up before-spawn ownership'


@pytest.mark.parametrize('phase,child_state,expected', [
    ('prepared', 'unknown', True), ('spawning', 'dead', True),
    ('spawning', 'alive', False), ('spawning', 'unknown', False)])
def test_dead_creator_reclaims_only_a_proven_ended_handoff(monkeypatch, tmp_path, phase, child_state, expected):
    monkeypatch.setattr(execution, 'boot_identity', lambda: 'same-boot')
    monkeypatch.setattr(execution, 'owned_process_state', lambda _: 'dead')
    monkeypatch.setattr(execution, 'runtime_process_state', lambda *args: child_state)
    claim = dict(phase=phase, boot='same-boot', creator={'pid':1}, launcher={'pid':2},
                 census_scopes=[dict(roots=[str(tmp_path)], project=None)])
    assert execution.claim_reclaimable(claim) is expected


def test_old_boot_claim_is_reclaimable_without_reusing_a_pid(monkeypatch):
    monkeypatch.setattr(execution, 'boot_identity', lambda: 'linux:new-boot')
    monkeypatch.setattr(execution, 'owned_process_state', lambda _: pytest.fail('stale PID inspected'))
    assert execution.claim_reclaimable(dict(phase='spawning', boot='linux:old-boot'))


def test_claim_store_has_only_fixed_coordination_locks_after_many_releases(installation, tmp_path):
    for number in range(12):
        identity = str(number)
        session = LaunchSession(tmp_path/(identity+'.json'),identity)
        execution.execute_plan(installation(identity),session,identity,lambda *_: (None,'not spawned'))
    assert {p.name for p in (tmp_path/'claims').glob('*.lock')} == {
        'registry.lock', '.credential-admission.lock'}
    assert not list((tmp_path/'claims').glob('*.json'))


@pytest.mark.parametrize('operation', ['reclaim', 'release'])
@pytest.mark.parametrize('replacement', ['new_owner', 'removed'])
def test_claim_census_releases_registry_and_rechecks_owner(installation, tmp_path, monkeypatch, operation, replacement):
    import threading
    plan = installation('slot')
    session = LaunchSession(tmp_path / 'session.json', 'one')
    execution.execute_plan(plan, session, 'one', lambda *_: (os.getpid(), ''))
    claim_path = execution._install_claim_path(plan)
    acquired = threading.Event()
    def change_owner():
        with execution.session_lock(execution._claim_lock()):
            claim = execution._read_install_claim(claim_path)
            claim['owner'] = {'session': 'replacement', 'launch_id': 'new'}
            if replacement == 'removed':
                execution._unlink_claim(claim_path)
            else:
                execution._write_claim(claim_path, claim)
            acquired.set()
    def census(*args, **kwargs):
        worker = threading.Thread(target=change_owner)
        worker.start()
        assert acquired.wait(3), 'Process census held the registry lock'
        worker.join(3)
        return dict(reclaimable=True, abandonable=True, blockers={})
    monkeypatch.setattr(execution, 'claim_recovery', census)
    if operation == 'reclaim' and replacement == 'new_owner':
        with pytest.raises(CredentialError, match='changed during inspection'):
            execution.reclaim_claim(claim_path.stem)
    elif operation == 'reclaim':
        execution.reclaim_claim(claim_path.stem)
    else:
        assert execution.release_dead_plan(session, 'one') is True
    if replacement == 'removed':
        assert not claim_path.exists()
    else:
        assert execution._read_install_claim(claim_path)['owner']['launch_id'] == 'new'


def test_unrelated_claim_churn_cannot_starve_acquisition(installation, tmp_path, monkeypatch):
    original = execution.read_owned_process
    changes = []
    def census(pid):
        changes.append(pid)
        execution._write_claim(tmp_path / 'claims' / ('b' * 64 + '.json'),
            dict(version=1, owner={'session': 'elsewhere'}, phase='prepared',
                 installation='unrelated', storage_roots={}, revision=len(changes)))
        return original(pid)
    monkeypatch.setattr(execution, 'read_owned_process', census)
    session = LaunchSession(tmp_path / 'session.json', 'one')
    plan = installation('slot')
    execution.execute_plan(plan, session, 'one', lambda *_: (None, 'not spawned'))
    assert not execution._install_claim_path(plan).exists()


def test_shared_write_root_refuses_even_with_different_installation_keys(installation, tmp_path):
    first, second = installation('first'), installation('second')
    second['installation'] += '-another-install'
    second['storage_roots']['multipersistent'] = first['storage_roots']['multipersistent']
    execution.execute_plan(first, LaunchSession(tmp_path/'a.json', 'a'), 'a', lambda *_: (os.getpid(), ''))
    with pytest.raises(CredentialError, match='exclusive'):
        execution.execute_plan(second, LaunchSession(tmp_path/'b.json', 'b'), 'b', lambda *_: pytest.fail('overlapping write'))


@pytest.mark.parametrize('root_count', [0, 1, 4, 16])
def test_registry_path_io_does_not_multiply_with_requested_roots(installation, tmp_path, monkeypatch, root_count):
    plan = installation('candidate')
    plan['storage_roots'] = {str(i): str(tmp_path/'candidate'/str(i)) for i in range(root_count)}
    recorded_roots = {tmp_path/'other'/str(i) for i in range(3)}
    old_path = tmp_path/'claims'/('b'*64+'.json')
    old_claim = dict(version=1, installation='another-install', exclusive=False,
                     storage_roots={str(i): str(p) for i, p in enumerate(sorted(recorded_roots))})
    with execution._registry_lock():
        execution._write_claim(old_path, old_claim)
    resolve = Path.resolve
    calls = {p: 0 for p in recorded_roots}
    def counted(path, *args, **kwargs):
        if path in calls:
            calls[path] += 1
        return resolve(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'resolve', counted)
    session = LaunchSession(tmp_path/'session.json', 'one')
    claim_path = execution._acquire_install_claim(plan, session, 'one')
    assert execution._read_install_claim(claim_path)['owner']['launch_id'] == 'one'
    assert execution._read_install_claim(old_path) == old_claim
    # Adding writable roots must not add filesystem calls for every pair of
    # old and new roots. An unrelated claim is resolved once, outside the
    # registry lock; only candidates are resolved again under it.
    assert set(calls.values()) == ({1} if root_count else {0})


def test_registry_re_resolves_paths_before_admitting_launch(installation, tmp_path, monkeypatch):
    plan = installation('candidate')
    old_root = tmp_path/'retargetable-root'
    old_path = tmp_path/'claims'/('b'*64+'.json')
    with execution._registry_lock():
        execution._write_claim(old_path, dict(version=1, installation='another-install',
            exclusive=False, storage_roots={'saves': str(old_root)}))
    resolve, read_identity = Path.resolve, execution.read_owned_process
    retargeted = False
    def resolve_current(path, *args, **kwargs):
        if path == old_root and retargeted:
            return resolve(Path(plan['storage_roots']['saves']), *args, **kwargs)
        return resolve(path, *args, **kwargs)
    def capture_identity(pid):
        nonlocal retargeted
        retargeted = True
        return read_identity(pid)
    monkeypatch.setattr(Path, 'resolve', resolve_current)
    monkeypatch.setattr(execution, 'read_owned_process', capture_identity)
    monkeypatch.setattr(execution, 'claim_reclaimable', lambda claim: False)
    session = LaunchSession(tmp_path/'session.json', 'one')
    with pytest.raises(CredentialError, match='already claimed'):
        execution._acquire_install_claim(plan, session, 'one')
    assert old_path.exists()
    assert not execution._install_claim_path(plan).exists()


def test_private_storage_cleanup_requires_a_recorded_unclaimed_container(installation, tmp_path):
    plan = installation('slot')
    session = LaunchSession(tmp_path/'session.json', 'one')
    execution.execute_plan(plan, session, 'one', lambda *_: (os.getpid(), ''))
    with pytest.raises(CredentialError, match='still claimed'):
        execution.remove_private_storage(tmp_path/'slot')
    execution.release_plan(session, 'one', cleanup_confirmed=True)
    execution.remove_private_storage(tmp_path/'slot')
    assert not (tmp_path/'slot').exists()
    with pytest.raises(CredentialError, match='Not a recorded'):
        execution.remove_private_storage(tmp_path/'Player Game')
    assert (tmp_path/'Player Game/game/saves/persistent').read_bytes() == b'player'


def test_operator_cannot_abandon_a_known_live_game(installation, tmp_path):
    plan = installation('slot')
    session = LaunchSession(tmp_path/'session.json', 'one')
    execution.execute_plan(plan, session, 'one', lambda *_: (os.getpid(), ''))
    with pytest.raises(CredentialError, match='may still be alive'):
        execution.reclaim_claim(execution._install_claim_path(plan).stem, abandon_unverified=True)


@pytest.mark.parametrize('agent_source', ['environment', 'envelope', 'both'])
def test_claim_maintenance_cannot_be_used_by_agent(monkeypatch, agent_source):
    from types import SimpleNamespace
    from vnflight import cli, credentials, launch_execution
    monkeypatch.setenv('VNFLIGHT_PRINCIPAL', 'agent' if agent_source != 'envelope' else 'operator')
    monkeypatch.delenv('VNFLIGHT_SESSION_ENVELOPE', raising=False)
    monkeypatch.setattr(credentials, 'load_session', lambda path: {
        'principal':'operator' if agent_source == 'environment' else 'agent'})
    def forbidden(*a, **kw):
        pytest.fail('Agent reached claim maintenance')
    for name in ('list_claims', 'reclaim_claim', 'remove_private_storage'):
        monkeypatch.setattr(launch_execution, name, forbidden)
    args = SimpleNamespace(session_file='supplied.json', release='a'*64,
        abandon_unverified=True, remove_storage='player-saves')
    with pytest.raises(CredentialError, match='operator-only'):
        cli.cmd_claims(args)


def test_machine_wide_registry_lock_waits_longer_than_a_session_lock(installation, tmp_path, monkeypatch):
    # Every launch on the computer shares the registry lock; concurrent
    # launchers under disk load must queue, not refuse after 5 s as busy.
    from vnflight import credentials
    registry = os.path.normcase(str(execution._claim_lock().absolute()))
    timeouts = []
    for module in (execution, credentials):
        original = module.session_lock
        def recording(path, timeout=5.0, *args, _original=original, **kwargs):
            if os.path.normcase(str(Path(path).absolute())) == registry:
                timeouts.append(timeout)
            return _original(path, timeout, *args, **kwargs)
        monkeypatch.setattr(module, 'session_lock', recording)
    plan = installation('slot')
    session = LaunchSession(tmp_path / 'session.json', 'one')
    execution.execute_plan(plan, session, 'one', lambda *_: (os.getpid(), ''))
    assert (tmp_path / 'slot' / '.vnflight-storage.json').exists()
    execution.release_plan(session, 'one', cleanup_confirmed=True)
    execution.list_claims()
    released = len(timeouts)
    assert released >= 8  # Acquisition, markers, admission, spawn record, release, listing.
    other = LaunchSession(tmp_path / 'other.json', 'two')
    execution.execute_plan(installation('other'), other, 'two', lambda *_: (os.getpid(), ''))
    monkeypatch.setattr(execution, 'claim_recovery',
                        lambda *a, **kw: dict(reclaimable=True, abandonable=True, blockers={}))
    execution.reclaim_claim(execution._install_claim_path(installation('other')).stem)
    assert len(timeouts) >= released + 2  # The reclaim's read and its locked removal.
    assert set(timeouts) == {execution._REGISTRY_LOCK_TIMEOUT_S} and execution._REGISTRY_LOCK_TIMEOUT_S >= 30


def test_every_registry_acquisition_and_claim_write_uses_the_registry_budget():
    # Stop, cancel and maintenance paths too: no direct session_lock on the
    # registry, and every claim or marker write runs inside its hold.
    import ast, inspect
    tree = ast.parse(inspect.getsource(execution))
    def name(node):
        return getattr(node.func, 'id', getattr(node.func, 'attr', None))
    def walk(node, function=None, held=False):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function, held = node.name, False
        if isinstance(node, ast.With) and any(
                isinstance(item.context_expr, ast.Call) and name(item.context_expr) == '_registry_lock'
                for item in node.items):
            for child in node.body:
                yield from walk(child, function, True)
            return
        if isinstance(node, ast.Call):
            yield name(node), function, held, node
        for child in ast.iter_child_nodes(node):
            yield from walk(child, function, held)
    calls = list(walk(tree))
    assert [f for n, f, _, _ in calls if n == 'session_lock'] == ['_registry_lock']
    writes = [(n, f, held) for n, f, held, node in calls
              if n == '_write_claim' or n == 'write_private_document' and f != '_write_claim']
    assert len(writes) >= 10
    assert all(held for _, _, held in writes), [w for w in writes if not w[2]]


@pytest.mark.skipif(os.name != 'nt', reason='Windows replace refuses open readers')
def test_claim_reads_outside_the_registry_take_its_lock(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from vnflight.credentials import _session_held_locks
    monkeypatch.setattr(execution, '_install_claim_directory', lambda: tmp_path / 'claims')
    (tmp_path / 'claims').mkdir()
    claim = tmp_path / 'claims' / 'owned.json'
    claim.write_text(json.dumps(dict(version=1, owner=dict(session='owned', launch_id='x'))), encoding='utf-8')
    registry = os.path.normcase(str(execution._claim_lock().resolve()))
    locked = []
    original = execution._read_install_claim
    monkeypatch.setattr(execution, '_read_install_claim', lambda path: locked.append(
        registry in getattr(_session_held_locks, 'paths', ())) or original(path))
    execution.local_session_running(SimpleNamespace(path=tmp_path / 'session.json'), 'owned')
    assert locked == [True]
    # A holder of the registry lock reads directly (the lock is not re-entrant).
    with execution._registry_lock():
        execution._read_install_claim_outside_lock(claim)
    assert locked == [True, True]


@pytest.mark.parametrize("as_json", [False, True])
def test_claims_confirms_storage_removal(tmp_path, monkeypatch, capsys, as_json):
    import json
    from vnflight import cli, launch_execution
    removed = []
    monkeypatch.setenv("VNFLIGHT_PRINCIPAL", "operator")
    monkeypatch.delenv("VNFLIGHT_SESSION_ENVELOPE", raising=False)
    monkeypatch.setattr(launch_execution, "remove_private_storage", removed.append)
    monkeypatch.setattr(launch_execution, "list_claims", lambda **kw: [])
    folder = str(tmp_path / "private slot")
    params = ["--json"] if as_json else []
    args = cli.build_parser().parse_args(params + ["claims", "--remove-storage", folder])
    assert cli.cmd_claims(args) == 0
    assert removed == [folder]
    output = capsys.readouterr().out
    if as_json:
        assert json.loads(output) == {"removed_storage": folder, "claims": []}
    else:
        assert "Removed private storage" in output and folder in output
