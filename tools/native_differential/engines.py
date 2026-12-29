"""Bounded engine workers; each worker retains the sequential native oracle.

Workers have independent interpreters, profiles, temporary files and Job Objects.
Only the coordinator merges reports, and missing/failed workers never count as
passes. Select private desktops for both serial and parallel measurements to
change only scheduling. Shared-desktop concurrent workers are refused.
"""
import argparse
from contextlib import nullcontext
import hashlib
import json
import math
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time

from .processes import ProcessLedger
from .metrics import HostLoad
from .desktop import WindowsDesktop, verify_worker_desktop
from .renderer import engine_environment


def write(path, value):
    path.write_text(json.dumps(value, indent=2), encoding='utf-8')


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def positive_seconds(value):
    result = float(value)
    if not math.isfinite(result) or result <= 0:
        raise argparse.ArgumentTypeError('Engine timeout must be positive and finite')
    return result


def add_arguments(parser):
    parser.add_argument('--engine-workers', type=int, choices=range(1, 7), default=1,
                        help='Independent engine processes; cases within an engine stay sequential (default: 1)')
    parser.add_argument('--engine-timeout', type=positive_seconds, default=5400,
                        help='Maximum wall seconds per engine worker (default: 5400)')
    parser.add_argument('--engine-worker', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--engine-desktop', choices=('shared', 'private'),
                        help='Defaults to private with concurrent workers, shared with one; use private for both timing baselines')


def worker_environment(root, desktop=None, proof=None, timeout=5400):
    environment = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONIOENCODING='utf-8')
    for key in ('VNFLIGHT_NATIVE_DESKTOP', 'VNFLIGHT_NATIVE_DESKTOP_PROOF', 'VNFLIGHT_NATIVE_WORKER_TIMEOUT'):
        environment.pop(key, None)
    if desktop is not None:
        environment.update(VNFLIGHT_NATIVE_DESKTOP=desktop.name, VNFLIGHT_NATIVE_DESKTOP_PROOF=str(proof),
                           VNFLIGHT_NATIVE_WORKER_TIMEOUT=str(timeout))
    for key, name in (('APPDATA', 'roaming'), ('LOCALAPPDATA', 'local'),
                      ('TEMP', 'temp'), ('TMP', 'temp'),
                      ('RENPY_PATH_TO_SAVES', 'saves'), ('RENPY_MULTIPERSISTENT', 'multipersistent')):
        directory = root / name
        directory.mkdir(parents=True, exist_ok=True)
        environment[key] = str(directory)
    environment['VNFLIGHT_NATIVE_WORKER_ROOT'] = str(root)
    environment['VNFLIGHT_MOVE_HOST_POINTER'] = '0'
    return environment


def reserve_port():
    """Choose a free loopback port that no other worker of this run was given.

    A run releases the port before its bridge starts, seconds later. Without a
    shared claim, another worker can be offered the same port in between.
    """
    claims = os.environ.get('VNFLIGHT_NATIVE_PORT_CLAIMS')
    for _attempt in range(100):
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        if not claims:
            return port
        try:
            (Path(claims) / str(port)).open('x').close()
        except FileExistsError:
            continue
        return port
    raise RuntimeError('No unclaimed loopback port')


def combine_reports(engines, reports):
    """Keep each engine's original evidence, requiring identical suite inputs."""
    if set(reports) != set(engines) or not reports:
        raise ValueError('Incomplete native engine reports')
    variable = {'engines', 'passed', 'failures', 'error', 'native_cache', 'seconds'}
    combined = None
    caches = []
    for name in engines:
        report = reports[name]
        if report.get('passed') is not True or report.get('error') or report.get('failures'):
            raise ValueError('Unsuccessful native engine report: ' + name)
        if set(report.get('engines', {})) != {name}:
            raise ValueError('Native worker reported a different engine: ' + name)
        fixed = {k: v for k, v in report.items() if k not in variable}
        if combined is None:
            combined = dict(fixed, engines={}, passed=False)
        elif fixed != {k: v for k, v in combined.items() if k not in variable}:
            raise ValueError('Native worker inputs differ: ' + name)
        combined['engines'][name] = report['engines'][name]
        if 'native_cache' in report:
            caches.append(report['native_cache'])
        if 'failures' in report:
            combined['failures'] = []
    if caches:
        if len(caches) != len(engines):
            raise ValueError('Native worker cache metadata is incomplete')
        combined['native_cache'] = dict(enabled=all(c.get('enabled') for c in caches),
            hits=sum(c.get('hits', 0) for c in caches), misses=sum(c.get('misses', 0) for c in caches))
    combined['passed'] = True
    return combined


def accept_worker_desktop(row, ledger, child, desktop):
    """Capture the reporting interpreter while its spawn handle is retained."""
    if desktop is None or row.get('worker_identity'):
        return
    proof = Path(row['output']).parent / 'desktop.json'
    if not proof.is_file():
        return
    from vnflight.process_ownership import adopt_spawned_process
    try:
        raw = proof.read_bytes()
    except PermissionError:
        # Windows may briefly deny a read after atomic publication. Leave the
        # worker unaccepted; the scheduler retries within its existing deadline.
        row['desktop']['proof_read_retries'] = row['desktop'].get('proof_read_retries', 0) + 1
        return
    observed = json.loads(raw.decode('utf-8'))
    spawned = next((s['identity'] for s in ledger.spawns if s['pid'] == child.pid), None)
    identity = adopt_spawned_process(spawned, observed.get('pid'))
    if (observed.get('expected') != desktop.name or observed.get('observed') != desktop.name
            or identity is None or not ledger.job.proves_member(identity)):
        raise ValueError('Native worker desktop identity is not the owned interpreter')
    ledger.add(identity)
    row['worker_identity'] = identity
    row['desktop']['proof'] = dict(path=str(proof), sha256=hashlib.sha256(raw).hexdigest())
    proof.with_suffix('.accepted').write_text('verified', encoding='utf-8')


def run_engines(script, engines, output, *, workers, timeout, arguments=(), desktop=None):
    """Run one complete subprocess per engine, with a bound on time and count."""
    if type(workers) is not int or workers not in range(1, 7) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('Invalid native worker limits')
    desktop = desktop or ('private' if workers > 1 else 'shared')
    if desktop not in ('private', 'shared') or workers > 1 and desktop != 'private':
        raise ValueError('Concurrent native workers require private desktops')
    if not engines or not all(re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]*', n) for n in engines):
        raise ValueError('Invalid native engine names')
    script, output = Path(script).resolve(), Path(output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    ports = output / 'ports'
    ports.mkdir()
    started = time.monotonic()
    schedule = dict(schema=1, workers=workers, desktop_mode=desktop, engine_timeout=timeout, started_at=time.time(),
                    jobs={}, passed=False, max_active=0, host_load=[])
    load = HostLoad(output)
    last_recorded = 0
    reports, active = {}, {}
    pending = iter(engines)
    exhausted = False
    summary = dict(passed=False, engines={})

    def persist():
        nonlocal last_recorded
        now = time.monotonic()
        if now - last_recorded >= 5:
            schedule['host_load'].append(load.sample())
        last_recorded = now
        schedule['seconds'] = time.monotonic() - started
        write(output / 'workers.json', schedule)

    def finish(name, *, cancelled=False):
        job = active.pop(name)
        row, ledger, child, log, worker_desktop = job
        try:
            row['returncode'] = child.poll()
            if cancelled:
                row['cancelled'] = True
            elif row['returncode'] == 0:
                # Do not silently turn a child's leaked game into a passing run.
                ledger.job.wait_empty(timeout=3)
            row['cleanup'] = ledger.finish()
        except BaseException as exc:
            row['error'] = repr(exc)
            try:
                row['cleanup'] = ledger.finish()
            except BaseException as cleanup_error:
                row['cleanup_error'] = repr(cleanup_error)
        finally:
            log.close()
            if worker_desktop is not None:
                try:
                    worker_desktop.close()
                except BaseException as exc:
                    row['cleanup_error'] = repr(exc)
            row['finished_at'] = time.time()
            row['seconds'] = time.monotonic() - row.pop('_started')
        if (cancelled or row.get('returncode') != 0 or row.get('error') or row.get('cleanup_error')
                or row.get('cleanup', {}).get('owned_process_cleanup_verified') is not True):
            raise RuntimeError('Native worker failed: ' + name + '; see ' + row['log'])
        if worker_desktop is not None:
            proof = Path(row['output']).parent / 'desktop.json'
            observed = json.loads(proof.read_text(encoding='utf-8'))
            if (observed != dict(expected=worker_desktop.name, observed=worker_desktop.name,
                                 pid=row.get('worker_identity', {}).get('pid'))
                    or digest(proof) != row['desktop'].get('proof', {}).get('sha256')):
                raise ValueError('Native worker desktop differs: ' + name)
        report_path = Path(row['output']) / 'summary.json'
        report = json.loads(report_path.read_text(encoding='utf-8'))
        # Validate before recording success, including exact engine membership.
        combine_reports({name: engines[name]}, {name: report})
        reports[name] = report
        row['summary'] = dict(path=str(report_path), sha256=digest(report_path))
        row['passed'] = True

    try:
        while active or not exhausted:
            changed = False
            # Reap before filling free slots: never start more work after a failure.
            for name, (row, ledger, child, log, worker_desktop) in list(active.items()):
                # The bound includes scheduling/observation delay. A completion
                # first observed after the deadline is not timely evidence.
                if time.monotonic() - row['_started'] >= timeout:
                    row['timed_out'] = True
                    raise TimeoutError('Native engine worker timed out: ' + name)
                accept_worker_desktop(row, ledger, child, worker_desktop)
                if child.poll() is not None:
                    finish(name)
                    changed = True
                    print(name + ' engine worker passed', flush=True)
            while len(active) < workers and not exhausted:
                name = next(pending, None)
                if name is None:
                    exhausted = True
                    break
                root = output / ('worker-' + name)
                root.mkdir()
                manifest = root / 'engines.json'
                write(manifest, {name: engines[name]})
                row = dict(output=str(root / 'run'), log=str(root / 'worker.log'),
                           started_at=time.time(), _started=time.monotonic(), passed=False)
                schedule['jobs'][name] = row
                ledger = ProcessLedger(row)
                log = (root / 'worker.log').open('w', encoding='utf-8')
                command = [sys.executable, str(script), '--engines', str(manifest),
                           '--output', row['output'], '--engine-worker', *arguments]
                row['command'] = command
                worker_desktop = None
                try:
                    if desktop == 'private':
                        worker_desktop = WindowsDesktop(row.setdefault('desktop', {}))
                    with worker_desktop.creation() if worker_desktop is not None else nullcontext():
                        child = ledger.spawn(command, cwd=script.parent.parent,
                            env=dict(engine_environment(engines[name], worker_environment(
                                root / 'profile', worker_desktop, root / 'desktop.json', timeout)),
                                VNFLIGHT_NATIVE_PORT_CLAIMS=str(ports)),
                            stdout=log, stderr=subprocess.STDOUT,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                except BaseException:
                    try:
                        row['cleanup'] = ledger.finish()
                    finally:
                        log.close()
                        if worker_desktop is not None:
                            worker_desktop.close()
                    raise
                active[name] = (row, ledger, child, log, worker_desktop)
                for running in active.values():
                    accept_worker_desktop(*running[:3], running[4])
                changed = True
                schedule['max_active'] = max(schedule['max_active'], len(active))
                print(name + ' engine worker starting', flush=True)
            if changed or time.monotonic() - last_recorded >= 5:
                persist()
            if active:
                time.sleep(.2)
        summary = combine_reports(engines, reports)
        schedule['passed'] = True
    except BaseException as exc:
        summary['error'] = repr(exc)
        raise
    finally:
        for name in list(active):
            try:
                finish(name, cancelled=True)
            except BaseException as exc:
                schedule.setdefault('cleanup_errors', []).append(repr(exc))
        schedule['finished_at'] = time.time()
        schedule['seconds'] = time.monotonic() - started
        persist()
        summary['engine_execution'] = dict(path=str(output / 'workers.json'), sha256=digest(output / 'workers.json'))
        summary['seconds'] = schedule['seconds']
        write(output / 'summary.json', summary)
    return 0 if summary['passed'] else 1
