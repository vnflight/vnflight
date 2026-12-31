"""Native Linux claim census; only this test's child is ever terminated."""
import os
from pathlib import Path
import subprocess
import sys
import pytest
from vnflight.process_ownership import runtime_process_state, read_owned_process, owned_process_state


@pytest.mark.skipif(os.name == 'nt' or not Path('/proc').is_dir(), reason='Linux procfs identity')
def test_project_scoped_census_recovers_after_child_exit(tmp_path):
    project = tmp_path/'owned-project'
    project.mkdir()
    root = str(Path(sys.executable).resolve().parent)
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', str(project)])
    try:
        identity = read_owned_process(child.pid)
        assert owned_process_state(identity) == 'alive'
        assert runtime_process_state([root], str(project)) == 'alive'
        assert runtime_process_state([root], str(tmp_path/'different-project')) == 'dead'
    finally:
        child.terminate()
        child.wait(timeout=30)
    assert owned_process_state(identity) == 'dead'
    assert runtime_process_state([root], str(project)) == 'dead'


@pytest.mark.skipif(os.name == 'nt' or not Path('/proc').is_dir(), reason='Linux procfs identity')
def test_unscoped_claim_census_ignores_inaccessible_services_older_than_creator(
    tmp_path, monkeypatch, fixture_census_pids
):
    # Model an unreadable service using our real /proc row. No ambient service
    # or concurrent process is needed to exercise the start-tick comparison.
    creator = read_owned_process(os.getpid())
    service = Path('/proc') / str(os.getpid())
    readlink = os.readlink

    def inaccessible(path, *args, **kwargs):
        if path == service / 'exe':
            raise PermissionError
        return readlink(path, *args, **kwargs)

    monkeypatch.setattr(os, 'readlink', inaccessible)
    assert runtime_process_state([tmp_path], creator=creator) == 'unknown'
    later = dict(creator, linux_start_ticks=creator['linux_start_ticks'] + 1)
    assert runtime_process_state([tmp_path], creator=later) == 'dead'


def _linux_identity(pid, ticks):
    return dict(pid=pid, created_at=1000.0 + ticks / 100.0, executable='/usr/bin/python3',
                linux_start_ticks=ticks, linux_boot_id='fixture-boot', linux_uid=1000)


def test_a_launch_session_keeps_the_engine_after_its_launcher_exits(monkeypatch):
    """A model of Linux /proc rows, so this rule runs on every platform.

    The launcher (PID 100, session leader of its new session) has exited;
    its engine was reparented to init but stays in session 100.
    """
    from vnflight import process_ownership as po
    launcher = _linux_identity(100, 100)
    rows = [
        dict(pid=200, parent_pid=1, session=100, ticks=200),  # the engine, reparented
        dict(pid=300, parent_pid=200, session=100, ticks=300),  # the engine's own child
        dict(pid=400, parent_pid=1, session=400, ticks=400),  # another session
        dict(pid=500, parent_pid=1, session=100, ticks=50),  # a member older than the launcher
        dict(pid=600, parent_pid=1, session=100, ticks=600),  # its PID taken before the identity read
    ]
    identities = {row['pid']: _linux_identity(row['pid'], row['ticks']) for row in rows}
    identities[600] = _linux_identity(600, 601)
    monkeypatch.setattr(po, '_launch_census_rows', lambda: (None, rows))
    monkeypatch.setattr(po, 'read_owned_process', lambda pid: dict(identities[pid]))
    monkeypatch.setattr(po, 'owned_process_state', lambda record: 'alive')
    found = sorted(child['pid'] for child in po.capture_launched_children(launcher))
    assert found == [200, 300]
    # Only the held launcher's session counts: an unheld child's session is not proof.
    child_rows = [dict(pid=700, parent_pid=1, session=200, ticks=700)]
    identities[700] = _linux_identity(700, 700)
    monkeypatch.setattr(po, '_launch_census_rows', lambda: (None, rows + child_rows))
    assert 700 not in [child['pid'] for child in po.capture_launched_children(launcher)]


@pytest.mark.parametrize('launcher_state', ['alive', 'dead'])
def test_without_the_spawn_handle_only_a_running_launcher_proves_its_children(monkeypatch, launcher_state):
    """A stop holds no spawn handle: the launcher's PID is its own only while
    it runs, so it must be alive after the census was read, or nothing counts."""
    from vnflight import process_ownership as po
    launcher = _linux_identity(100, 100)
    rows = [dict(pid=200, parent_pid=100, session=100, ticks=200)]
    events = []
    def census():
        events.append('census')
        return None, rows
    def state(record):
        events.append(('state', record['pid']))
        return launcher_state if record['pid'] == 100 else 'alive'
    monkeypatch.setattr(po, '_launch_census_rows', census)
    monkeypatch.setattr(po, 'read_owned_process', lambda pid: _linux_identity(pid, 200))
    monkeypatch.setattr(po, 'owned_process_state', state)
    found = [child['pid'] for child in po.capture_launched_children(launcher, handle_held=False)]
    assert found == ([200] if launcher_state == 'alive' else [])
    assert events[:2] == ['census', ('state', 100)]  # Checked after the census, not before.


@pytest.mark.parametrize('state,threads,expected', [
    ('alive', {'S', 'R'}, ['stop', 'resume']),
    ('alive', {'T'}, []),
    ('mismatch', {'S'}, []),
    ('unknown', {'S'}, []),
])
def test_linux_launcher_freeze_requires_identity_and_unwinds_on_error(monkeypatch, state, threads, expected):
    from types import SimpleNamespace
    from vnflight import process_ownership as po

    operations = []
    closed = []
    record = _linux_identity(100, 100)
    monkeypatch.setattr(po, 'os', SimpleNamespace(
        name='posix', getpid=lambda: 1, getsid=lambda pid: pid,
        pidfd_open=lambda pid: 7, close=closed.append))
    monkeypatch.setattr(po, 'signal', SimpleNamespace(
        SIGSTOP='stop', SIGCONT='resume',
        pidfd_send_signal=lambda fd, sig: operations.append((fd, sig))))
    monkeypatch.setattr(po, 'owned_process_state', lambda rec: state)
    checks = iter([threads, {'T', 'S'}, {'T'}])
    monkeypatch.setattr(po, '_launcher_thread_states', lambda pid: next(checks), raising=False)
    with pytest.raises(RuntimeError, match='census'):
        with po.held_owned_process(record) as pinned:
            assert not pinned  # No authority to chase a PID after exit.
            if expected:
                assert operations == [(7, 'stop')]
                assert next(checks, None) is None
            raise RuntimeError('census')
    assert operations == [(7, sig) for sig in expected]
    assert closed == [7]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="real Linux exec")
def test_linux_shell_exec_is_same_owned_process_and_foreign_child_survives():
    import time
    from vnflight import process_ownership as po

    child = subprocess.Popen(
        ["/bin/sh", "-c", 'read go; exec "$1" -c "import time; time.sleep(60)"', "fixture", sys.executable],
        stdin=subprocess.PIPE,
    )
    foreign = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        record = po.read_owned_process(child.pid)
        child.stdin.write(b"go\n")
        child.stdin.flush()
        deadline = time.monotonic() + 5
        while po.read_owned_process(child.pid)["executable"] == record["executable"]:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        current = po.read_owned_process(child.pid)
        assert current["linux_start_ticks"] == record["linux_start_ticks"]
        assert po.owned_process_state(record) == "alive"
        assert po.terminate_owned_process(record)
        child.wait(timeout=5)
        assert foreign.poll() is None
    finally:
        for proc in (child, foreign):
            if proc.poll() is None:
                proc.kill()
            proc.wait()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux comm truncation")
def test_linux_identity_tolerates_non_utf8_comm(monkeypatch):
    from vnflight import process_ownership as po

    original = Path.read_text
    pid = os.getpid()

    def read(path, *args, **kwargs):
        if str(path) == "/proc/%s/stat" % pid:
            assert kwargs.get("errors") == "replace"
            return original(path, *args, **kwargs).replace("(", "(\ufffd", 1)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    record = po.read_owned_process(pid)
    assert po.owned_process_state(record) == "alive"
    assert po.pid_state(pid) == "alive"


@pytest.mark.skipif(os.name == "nt", reason="real POSIX exec and PATH semantics")
@pytest.mark.parametrize("mode", ["venv", "path"])
def test_posix_real_launch_preserves_python_environment(tmp_path, monkeypatch, mode):
    import venv
    from vnflight import lib

    venv_root = tmp_path / "venv"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(venv_root)
    python = venv_root / "bin" / "python"
    assert python.is_symlink()
    (tmp_path / "python").write_text("not executable", encoding="utf-8")
    children = []
    popen = subprocess.Popen

    def tracked(*args, **kwargs):
        child = popen(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(subprocess, "Popen", tracked)
    env = dict(os.environ, PATH=str(python.parent) + os.pathsep + os.environ.get("PATH", ""))
    command = "venv/bin/python" if mode == "venv" else "python"
    try:
        pid, error = lib._launch_subprocess(
            [command, "-c", "import sys; from pathlib import Path; Path('prefix.txt').write_text(sys.prefix)"],
            cwd=str(tmp_path),
            environment=env,
        )
        assert pid is not None, error
        assert children[0].wait(timeout=15) == 0
        assert Path((tmp_path / "prefix.txt").read_text(encoding="utf-8")) == venv_root
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=30)
