"""Identity-owned gate cleanup; command-path matches are diagnostics only."""
import argparse
import ctypes
from datetime import datetime
from ctypes import wintypes
import json
import ntpath
import os
import re
from pathlib import Path
import subprocess
import sys
import time

if __package__:
    from .spawn import GateSpawns, factory_call
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from tools.native_differential.spawn import GateSpawns, factory_call


def windows_arguments(command_line):
    if os.name!='nt': raise RuntimeError('This owned-process matcher requires Windows')
    shell=ctypes.WinDLL('shell32',use_last_error=True)
    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    split=shell.CommandLineToArgvW
    split.argtypes=(wintypes.LPCWSTR,ctypes.POINTER(ctypes.c_int))
    split.restype=ctypes.POINTER(wintypes.LPWSTR)
    kernel.LocalFree.argtypes=(wintypes.HLOCAL,)
    kernel.LocalFree.restype=wintypes.HLOCAL
    count=ctypes.c_int()
    arguments=split(command_line,ctypes.byref(count))
    if not arguments: raise ctypes.WinError(ctypes.get_last_error())
    try: return [arguments[index] for index in range(count.value)]
    finally: kernel.LocalFree(ctypes.cast(arguments,wintypes.HLOCAL))


def normalized_path(value):
    # normpath collapses repeated separators and dot components; replacing only
    # slash direction would miss command lines containing doubled backslashes.
    return ntpath.normcase(ntpath.normpath(value.replace('/','\\')))


def matches_owned_project(command_line,project):
    if not isinstance(command_line,str) or not command_line: return False
    owned=normalized_path(str(project))
    if not ntpath.isabs(owned) or owned==ntpath.dirname(owned):
        raise ValueError('An explicit non-root absolute owned project is required')
    for argument in windows_arguments(command_line):
        candidate=normalized_path(argument)
        if not ntpath.isabs(candidate): continue
        if candidate==owned or candidate.startswith(owned+'\\'): return True
    return False


def processes():
    # This fixed read-only census is an observer, never a game launch.
    with factory_call():
        return _processes()


def _processes():
    command=['powershell','-NoProfile','-NonInteractive','-Command',
        '[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false); '
        'Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID } | '
        'Select-Object ProcessId,ParentProcessId,CommandLine,CreationDate,ExecutablePath | ConvertTo-Json -Compress']
    # Retry only this read-only query. Never retry an engine action or terminate
    # by PID without the existing ownership/creation-time revalidation.
    for timeout in (10, 30):
        try:
            result=subprocess.run(command, capture_output=True,text=True,
                encoding='utf-8',errors='strict',check=True,timeout=timeout,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            break
        except subprocess.TimeoutExpired:
            if timeout == 30: raise
    value=json.loads(result.stdout or '[]')
    return [value] if isinstance(value,dict) else value


def find_owned_processes(project):
    """Read-only lookup; expose identity metadata, never raw command lines."""
    project=Path(project).resolve()
    owned=normalized_path(str(project))
    if owned==ntpath.dirname(owned): raise ValueError('Project cannot be a filesystem root')
    return [dict(pid=int(row['ProcessId']),creation_time=row.get('CreationDate'),
        executable=row.get('ExecutablePath')) for row in processes()
        if int(row['ProcessId'])!=os.getpid() and matches_owned_project(row.get('CommandLine'),project)]


def _windows_lifetime(handle):
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    read = kernel.GetProcessTimes
    read.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    read.restype = wintypes.BOOL
    created, exited, system, user = [wintypes.FILETIME() for _ in range(4)]
    if not read(int(handle), ctypes.byref(created), ctypes.byref(exited),
                ctypes.byref(system), ctypes.byref(user)):
        raise ctypes.WinError(ctypes.get_last_error())
    ticks = lambda value: (int(value.dwHighDateTime) << 32) | int(value.dwLowDateTime)
    return ticks(created), ticks(exited) or None


def _windows_parent(handle):
    class Information(ctypes.Structure):
        _fields_ = [('ExitStatus', wintypes.LONG), ('PebBaseAddress', ctypes.c_void_p),
                    ('AffinityMask', ctypes.c_size_t), ('BasePriority', wintypes.LONG),
                    ('UniqueProcessId', ctypes.c_size_t), ('ParentProcessId', ctypes.c_size_t)]
    query = ctypes.WinDLL('ntdll').NtQueryInformationProcess
    query.argtypes = [wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p,
                      wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)]
    query.restype = wintypes.LONG
    result, size = Information(), wintypes.ULONG()
    if query(int(handle), 0, ctypes.byref(result), ctypes.sizeof(result), ctypes.byref(size)) != 0:
        raise OSError('Unable to prove gate child parentage')
    return int(result.ParentProcessId)


def _creation_ticks(value):
    """CIM is a rejection prefilter only; held handles still prove identity."""
    if not isinstance(value, str):
        return None
    try:
        if value.startswith('/Date('):
            match = re.match(r'^/Date\((-?\d+)', value)
            if match is None:
                return None
            milliseconds = int(match.group(1))
            return milliseconds * 10000 + 116444736000000000
        date = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if date.tzinfo is None:
            return None
        return int(date.timestamp() * 10000000) + 116444736000000000
    except (ValueError, OverflowError):
        return None


class ProcessLedger(GateSpawns):
    """Report-local ownership and exit evidence, captured before identity reuse.

    Only a retained Popen or a session's exact process record authorizes a signal.
    A command line mentioning the project never grants that authority.
    """
    def __init__(self, report):
        self.report = report
        self.identities = report.setdefault('owned_processes', [])
        self.deaths = report.setdefault('process_exits', [])
        self.children = []
        self.spawns = report.setdefault('spawned_processes', [])
        self.job_members = report.setdefault('job_process_members', [])
        self.descendants = {}
        self.job = None
        self._census_before = None
        self.report['process_cleanup_scope'] = 'owned_roots_and_inherited_children'


    def _start_process_census(self):
        if self._census_before is None:
            try:
                self._census_before = {(row['ProcessId'], row.get('CreationDate')) for row in processes()}
            except Exception as exc:
                self.report['external_process_census'] = dict(diagnostic_only=True,
                    ok=False, census_error='Initial census failed: ' + repr(exc))

    def add(self, identity):
        if not isinstance(identity, dict):
            raise ValueError('Missing gate process identity')
        from vnflight.process_ownership import _valid_owned_record
        if not _valid_owned_record(identity):
            raise ValueError('Invalid gate process identity')
        if identity not in self.identities:
            self.identities.append(dict(identity))
        if (self.job is not None
                and not any(row['identity'] == identity for row in self.job_members)
                and self.job.proves_member(identity)):
            self.job_members.append(dict(identity=dict(identity), verified_member_at=time.time()))

    def capture(self, process):
        from vnflight.process_ownership import read_owned_process
        if any(child is process for child, _ in self.children):
            return
        # Retain the authoritative handle even if the identity query fails.
        spawn = dict(pid=process.pid, identity=None)
        self.spawns.append(spawn)
        self.children.append((process, spawn))
        if process.poll() is not None:
            return
        try:
            identity = read_owned_process(process.pid)
        except ProcessLookupError:
            if process.poll() is None:
                raise
        else:
            self.add(identity)
            spawn['identity'] = identity

    def session(self, runtime):
        for reservation in runtime.refresh().get('reservations', {}).values():
            if reservation.get('process'):
                self.add(reservation['process'])

    def live_slot(self, slot):
        # Caller first runs the slot owner's parent-lifetime child capture.
        for name in ('_bridge_owner', '_launch_owner'):
            if slot.get(name):
                self.add(slot[name])
        for identity in slot.get('_launch_children', {}).values():
            self.add(identity)
        if slot.get('_credential_runtime'):
            self.session(slot['_credential_runtime'])
        for name in ('_game_process', '_bridge_process'):
            if slot.get(name) is not None:
                self.capture(slot[name])

    def _capture_descendants(self):
        """Prove bootstrap children from held parent lifetimes, never argv paths."""
        if os.name != 'nt':
            return 0
        parents = [(child.pid, child._handle) for child, _ in self.children
                   if getattr(child, '_handle', None)]
        if not parents:
            return 0
        from vnflight.process_ownership import _owned_windows_handle, _owned_windows_identity
        parents.extend((pid, row[1]) for pid, row in self.descendants.items())
        seen = {pid for pid, _ in parents}
        rows = processes()
        added = 0
        while parents:
            parent, parent_handle = parents.pop()
            born, ended = _windows_lifetime(parent_handle)
            for row in rows:
                candidate = int(row['ProcessId'])
                if row.get('ParentProcessId') != parent or candidate in seen:
                    continue
                approximate = _creation_ticks(row.get('CreationDate'))
                if approximate is not None and approximate < born - 10000:
                    continue
                context = _owned_windows_handle(candidate)
                entered = retained = False
                try:
                    kernel, handle = context.__enter__()
                    entered = True
                    birth, _ = _windows_lifetime(handle)
                    if (_windows_parent(handle) != parent or birth < born
                            or (ended is not None and birth > ended)):
                        continue
                    seen.add(candidate)
                    try:
                        self.add(_owned_windows_identity(kernel, handle, candidate))
                    except ProcessLookupError:
                        pass  # An exited intermediate may still own a live child.
                    self.descendants[candidate] = (context, handle)
                    retained = True
                    parents.append((candidate, handle))
                    added += 1
                except ProcessLookupError:
                    pass
                except OSError as exc:
                    # Lack of access establishes no ownership and cannot hide
                    # the other candidates still waiting in this snapshot.
                    self.report.setdefault('process_discovery_warnings', []).append(
                        dict(pid=candidate, error=type(exc).__name__))
                finally:
                    if entered and not retained:
                        context.__exit__(None, None, None)
        return added

    def _dead(self, identity, method):
        if identity is not None and not any(row['identity'] == identity for row in self.deaths):
            self.deaths.append(dict(identity=dict(identity), verified_dead_at=time.time(), method=method))

    def finish(self):
        """Attempt every owned process; one failure cannot skip other cleanup."""
        from vnflight.process_ownership import owned_process_state, terminate_owned_process
        errors = []
        job_finished = False
        if self.job is None:
            errors.append('No pre-execution job containment; descendants are unverified')
        else:
            try:
                self.job.finish()
                job_finished = True
            except Exception as exc:
                errors.append(type(exc).__name__ + ': ' + str(exc))
        if self.children and os.name != 'nt':
            errors.append('Native gate descendant verification is supported only on Windows')
        def capture():
            try:
                return self._capture_descendants()
            except Exception as exc:
                errors.append(type(exc).__name__ + ': ' + str(exc))
                return 0
        if self.job is None:
            capture()
        for child, spawn in self.children:
            if spawn.get('verified_dead_at'):
                continue
            identity = spawn['identity']
            try:
                if child.poll() is None:
                    child.terminate()  # Popen holds the original Windows handle.
                child.wait(timeout=10)
                spawn.update(verified_dead_at=time.time(), method='held_process_wait', exit_code=child.returncode)
                self._dead(identity, 'held_process_wait')
            except Exception as exc:
                errors.append(type(exc).__name__ + ': ' + str(exc))
        if job_finished:
            # Membership was checked against each exact identity before exit.
            # An empty, closed job proves those processes dead without querying
            # historical PIDs that may now belong to inaccessible successors.
            for row in self.job_members:
                self._dead(row['identity'], 'verified_job_empty')
        try:
            # A final snapshot after stopping each generation closes spawn races.
            for generation in range(4):
                for identity in self.identities:
                    if any(row['identity'] == identity for row in self.deaths):
                        continue
                    try:
                        if owned_process_state(identity) != 'dead' and not terminate_owned_process(identity):
                            raise RuntimeError('Gate process cleanup is unconfirmed: ' + str(identity['pid']))
                        # The exact-identity terminator returns True only on exit.
                        self._dead(identity, 'exact_identity')
                    except Exception as exc:
                        errors.append(type(exc).__name__ + ': ' + str(exc))
                if self.job is not None or not capture():
                    break
            else:
                errors.append('Gate descendants continued spawning during cleanup')
        finally:
            for context, _ in self.descendants.values():
                context.__exit__(None, None, None)
            self.descendants.clear()
        result = dict(owned_process_cleanup_verified=not errors, remaining_pids=[
            identity['pid'] for identity in self.identities
            if not any(row['identity'] == identity for row in self.deaths)])
        result['scope'] = 'owned_roots_and_inherited_children'
        # A Job cannot own launches delegated to WMI, COM or another service.
        # Observe new external identities, without claiming attribution or
        # signalling them. Keep this census even when the Job was emptied.
        if self._census_before is not None and 'external_process_census' not in self.report:
            try:
                known = {row['pid'] for row in self.identities} | {os.getpid()}
                self.report['external_process_census'] = dict(diagnostic_only=True, ok=True,
                    attribution='unknown; includes unrelated operator/system activity',
                    new_processes=[dict(pid=row['ProcessId'], created_at=row.get('CreationDate'),
                                        executable=row.get('ExecutablePath')) for row in processes()
                        if row['ProcessId'] not in known
                        and (row['ProcessId'], row.get('CreationDate')) not in self._census_before])
            except Exception as exc:
                self.report['external_process_census'] = dict(diagnostic_only=True,
                    ok=False, census_error='Exit census failed: ' + repr(exc))
        if errors:
            result['errors'] = errors
        return result


def cleanup(project, timeout=10):
    """Read-only residual census; paths are not evidence of process ownership.

    Kept as the command-line diagnostic entry point. Call ProcessLedger.finish
    to stop an owned gate process and prove its death instead.
    """
    project = Path(project).resolve()
    if os.name != 'nt':
        raise NotImplementedError('Native gate residual census is supported only on Windows')
    candidates = find_owned_processes(project)
    return dict(project=str(project), path_matches=candidates, diagnostic_only=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--project', type=Path, required=True)
    parser.add_argument('--list-only', action='store_true')
    parser.add_argument('--timeout', type=float, default=10)
    args = parser.parse_args()
    print(json.dumps(cleanup(args.project)))
