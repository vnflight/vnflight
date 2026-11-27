"""Exact process identities for reservation-local cleanup; no name-based killing."""
from __future__ import annotations

import ctypes
import calendar
import json
import os
import math
import signal
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path


def boot_identity():
    """Stable boot identity, not wall-clock-minus-uptime rounding."""
    if os.name == 'nt':
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                    r'SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management\PrefetchParameters') as key:
                value, kind = winreg.QueryValueEx(key, 'BootId')
                return 'windows:' + str(value) if kind == winreg.REG_DWORD else None
        except OSError:
            return None
    path = Path('/proc/sys/kernel/random/boot_id')
    if path.exists():
        return 'linux:' + path.read_text().strip()
    try:
        return subprocess.check_output(['sysctl', '-n', 'kern.boottime'], text=True, timeout=5).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def runtime_process_state(roots, project=None, *, creator=None):
    """Conservative liveness census for a handoff that never registered.

    This grants no signal authority. An exited wrapper isn't enough: a native
    child anywhere in the shipped runtime must also be absent.
    """
    if not roots:
        return 'unknown'
    roots = [Path(os.path.realpath(p)) for p in roots]
    try:
        if os.name == 'nt':
            names = None  # Walk the roots for executable names only if a row needs them.
            unknown = False
            candidates = []
            for row in _windows_process_rows():
                path = row.get('executable')
                if path:
                    real = Path(os.path.realpath(path))
                    if any(real.is_relative_to(root) for root in roots):
                        if not project:
                            return 'alive'
                        candidates.append(row)
                else:
                    if names is None:
                        names = {p.name.lower() for root in roots for p in root.rglob('*.exe')}
                    if row.get('name', '').lower() in names:
                        unknown = True
            if candidates:
                try:
                    commands = _windows_command_lines([row['pid'] for row in candidates])
                except (OSError, ValueError, subprocess.SubprocessError):
                    commands = {}  # A failed query cannot prove a live row absent.
                for row in candidates:
                    try:
                        current = read_owned_process(row['pid'])
                    except ProcessLookupError:
                        continue  # Native identity query proves this PID has exited.
                    except (OSError, ValueError):
                        unknown = True
                        continue
                    captured = {key: row.get(key) for key in ('pid', 'created_at', 'executable')}
                    if _owned_identity_state(captured, current) != 'alive':
                        # A reused PID may itself be a game. Never use its argv
                        # to dismiss the process from the captured census.
                        unknown = True
                        continue
                    command = commands.get(row['pid'])
                    if not command:
                        unknown = True
                        continue
                    # The launch splitter's rules; a quote left open
                    # is still malformed, so the process stays unknown.
                    from .lib import split_windows_command_line
                    try:
                        args = split_windows_command_line(command, strict=True)
                    except ValueError:
                        unknown = True
                        continue
                    if any(os.path.normcase(os.path.realpath(arg)) == os.path.normcase(os.path.realpath(project)) for arg in args):
                        return 'alive'
            return 'unknown' if unknown else 'dead'
        if Path('/proc').is_dir():
            unknown = False
            creator_uid = creator.get('linux_uid') if isinstance(creator, dict) else os.getuid()
            # A non-dumpable user service (e.g. systemd --user) can deny exe
            # reads even to its UID. A recorded creator's stable boot/ticks
            # can prove such a process predates this launch, without trusting
            # editable argv or a wall-clock timestamp.
            creator_ticks = None
            if (isinstance(creator, dict) and type(creator.get('linux_start_ticks')) is int
                    and creator['linux_start_ticks'] > 0
                    and creator.get('linux_boot_id') == Path('/proc/sys/kernel/random/boot_id').read_text().strip()):
                creator_ticks = creator['linux_start_ticks']
            for entry in Path('/proc').iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    # Kernel threads and zombies have no executable workload.
                    # Their exe link may be denied rather than missing; that
                    # says nothing about whether our launched game survived.
                    args = (entry/'cmdline').read_bytes().split(b'\0')
                    if not any(args):
                        continue
                    if project:
                        if not any(os.path.realpath(os.fsdecode(arg)) == os.path.realpath(project) for arg in args if arg):
                            continue
                    real = Path(os.path.realpath(os.readlink(entry / 'exe')))
                    if any(real.is_relative_to(root) for root in roots):
                        return 'alive'
                except FileNotFoundError:
                    continue
                except OSError:
                    try:
                        # A child of this unprivileged launcher cannot become
                        # another user's process. Inaccessible same-user rows
                        # still prevent a claim from being declared dead.
                        if (type(creator_uid) is int and creator_uid > 0
                                and entry.stat().st_uid != creator_uid):
                            continue
                        if creator_ticks is not None:
                            fields = (entry/'stat').read_text(errors='replace').rsplit(')', 1)[1].split()
                            if int(fields[19]) < creator_ticks:
                                continue
                    except FileNotFoundError:
                        continue
                    except (OSError, ValueError, IndexError):
                        pass
                    unknown = True
            return 'unknown' if unknown else 'dead'
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return 'unknown'


def _windows_process_rows():
    """Unicode Toolhelp census; inaccessible identities remain unknown.

    https://learn.microsoft.com/windows/win32/api/tlhelp32/ns-tlhelp32-processentry32w
    """
    from ctypes import wintypes as w
    class Entry(ctypes.Structure):
        _fields_ = [('dwSize', w.DWORD), ('cntUsage', w.DWORD), ('pid', w.DWORD),
                    ('heap', ctypes.c_size_t), ('module', w.DWORD), ('threads', w.DWORD),
                    ('parent', w.DWORD), ('priority', w.LONG), ('flags', w.DWORD),
                    ('name', w.WCHAR * 260)]
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = (w.DWORD, w.DWORD)
    kernel.CreateToolhelp32Snapshot.restype = w.HANDLE
    kernel.CloseHandle.argtypes = (w.HANDLE,)
    for name in ('Process32FirstW', 'Process32NextW'):
        fn = getattr(kernel, name)
        fn.argtypes, fn.restype = (w.HANDLE, ctypes.POINTER(Entry)), w.BOOL
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    if snapshot == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(entry)
        more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            try:
                row = read_owned_process(entry.pid)
            except ProcessLookupError:
                row = None
            except (OSError, ValueError):
                row = {'pid': entry.pid}
            if row is not None:
                yield dict(row, name=entry.name, parent_pid=entry.parent)
            more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
        if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.CloseHandle(snapshot)


def _windows_command_lines(pids):
    # One bounded query for this census, never a cached reclaim authorization.
    # Native identities are checked again before any returned argv is trusted.
    pids = sorted(set(pids))
    if not pids:
        return {}
    if any(type(pid) is not int or not 0 < pid <= 0xffffffff for pid in pids):
        raise ValueError('Invalid census process id')
    condition = ' OR '.join('ProcessId = %d' % pid for pid in pids)
    command = ('[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new(); '
               '@(Get-CimInstance Win32_Process -Filter "' + condition + '" '
               '-ErrorAction Stop | Select-Object ProcessId,CommandLine) '
               '| ConvertTo-Json -Compress')
    raw = subprocess.check_output(['powershell.exe', '-NoProfile', '-NonInteractive',
        '-WindowStyle', 'Hidden', '-Command', command], encoding='utf-8',
        timeout=15, stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)
    rows = json.loads(raw.lstrip('\ufeff')) if raw.strip() else []
    if isinstance(rows, dict):
        rows = [rows]  # Windows PowerShell unwraps a one-row pipeline.
    if not isinstance(rows, list):
        raise ValueError('Invalid census response')
    result = {}
    for row in rows:
        if (not isinstance(row, dict) or type(row.get('ProcessId')) is not int
                or row['ProcessId'] not in pids or row['ProcessId'] in result
                or (row.get('CommandLine') is not None and not isinstance(row['CommandLine'], str))):
            raise ValueError('Invalid census row')
        result[row['ProcessId']] = row.get('CommandLine')
    return result


def process_started_at(record):
    """Wall-clock seconds for diagnostics/registration bounds, never identity."""
    if not _valid_owned_record(record):
        raise ValueError('Invalid process identity')
    return record['created_at'] - (11644473600 if os.name == 'nt' else 0)


@contextmanager
def _owned_windows_handle(pid, terminate=False):
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x1000 | 0x100000 | (1 if terminate else 0), False, pid)
    if not handle:
        error = ctypes.get_last_error()
        if error == 87:
            raise ProcessLookupError(pid)
        raise OSError(error, "Process identity unavailable")
    try:
        yield kernel, handle
    finally:
        kernel.CloseHandle(handle)


def _windows_handle_exited(kernel, handle, timeout_ms=0):
    """Confirm exit from the retained handle, with a bounded optional wait."""
    from ctypes import wintypes
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    result = kernel.WaitForSingleObject(handle, timeout_ms)
    if result not in (0, 258):
        raise OSError('Process signal state unavailable')
    return result == 0


def _windows_handle_alive(kernel, handle):
    """An exited process can legitimately return STILL_ACTIVE (259)."""
    return not _windows_handle_exited(kernel, handle)


def _windows_creation_ticks(kernel, handle):
    from ctypes import wintypes
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
    creation, exit_time, system, user = [wintypes.FILETIME() for _ in range(4)]
    if not kernel.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(exit_time),
                                  ctypes.byref(system), ctypes.byref(user)):
        raise OSError("Process creation identity unavailable")
    return (creation.dwHighDateTime << 32) | creation.dwLowDateTime


def _owned_windows_identity(kernel, handle, pid):
    from ctypes import wintypes
    if not _windows_handle_alive(kernel, handle):
        raise ProcessLookupError(pid)
    try:
        ticks = _windows_creation_ticks(kernel, handle)
        kernel.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
        buffer = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buffer))
        if not kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            raise OSError("Process executable unavailable")
    except OSError:
        # Exit can race the successful liveness check above. The retained
        # handle identifies the same process even if its PID is later reused.
        # Only a signaled handle proves death; query failures alone do not.
        if not _windows_handle_alive(kernel, handle):
            raise ProcessLookupError(pid) from None
        raise
    return {"pid": pid, "created_at": ticks / 10000000.0, "executable": os.path.normcase(buffer.value)}


def read_process_lifetime(pid):
    """Creation identity for reaping only; never sufficient signal authority."""
    if type(pid) is not int or not 0 < pid <= 0xffffffff:
        raise ValueError("Invalid process id")
    if os.name == "nt":
        with _owned_windows_handle(pid) as (kernel, handle):
            if not _windows_handle_alive(kernel, handle):
                raise ProcessLookupError(pid)
            return dict(pid=pid, platform="windows", birth=_windows_creation_ticks(kernel, handle))
    if Path("/proc").is_dir():
        try:
            fields = Path("/proc/{}/stat".format(pid)).read_text(errors="replace").rsplit(")", 1)[1].split()
            if fields[0] == "Z":
                raise ProcessLookupError(pid)
            birth = int(fields[19])
        except FileNotFoundError:
            raise ProcessLookupError(pid) from None
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        if not boot:
            raise OSError("Boot identity unavailable")
        return dict(pid=pid, platform="linux", birth=birth, boot=boot)
    # ps supplies creation time even when comm is not an absolute executable.
    result = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="],
                            capture_output=True, text=True, timeout=5,
                            env=dict(os.environ, LC_ALL="C", TZ="UTC"))
    if result.returncode == 1 and not result.stdout.strip():
        raise ProcessLookupError(pid)
    fields = result.stdout.strip().split()
    if result.returncode or len(fields) != 5:
        raise OSError("Process creation identity unavailable")
    _, month, day, clock, year = fields
    months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    stamp = (int(year), months.index(month) + 1, int(day)) + tuple(map(int, clock.split(":"))) + (0, 0, 0)
    return dict(pid=pid, platform="posix", birth=calendar.timegm(stamp))


def capture_registered_process(pid):
    """Capture before publishing a claim; partial records are reaper-only.

    Windows reads both identities from the same process handle. POSIX captures
    creation first and accepts a full identity only when it agrees. No later
    watchdog lookup can adopt a successor.
    """
    if type(pid) is not int or not 0 < pid <= 0xffffffff:
        raise ValueError("Invalid process id")
    if os.name == "nt":
        with _owned_windows_handle(pid) as (kernel, handle):
            if not _windows_handle_alive(kernel, handle):
                raise ProcessLookupError(pid)
            lifetime = dict(pid=pid, platform="windows", birth=_windows_creation_ticks(kernel, handle))
            try:
                return _owned_windows_identity(kernel, handle, pid), lifetime
            except OSError:
                return None, lifetime
    try:
        lifetime = read_process_lifetime(pid)
    except (subprocess.SubprocessError, IndexError) as exc:
        raise OSError("Process lifetime unavailable") from exc
    try:
        owned = read_owned_process(pid)
        matches = (owned.get("linux_start_ticks") == lifetime["birth"]
                   and owned.get("linux_boot_id") == lifetime["boot"]
                   if lifetime["platform"] == "linux"
                   else owned["created_at"] == lifetime["birth"])
        return owned if matches else None, lifetime
    except (OSError, ValueError, StopIteration, subprocess.SubprocessError):
        return None, lifetime


def process_lifetime_state(record):
    """Compare the captured creation identity without acquiring kill authority."""
    try:
        if (not isinstance(record, dict)
                or record.get("platform") not in {"windows", "linux", "posix"}
                or type(record.get("birth")) is not int or record["birth"] <= 0
                or (record["platform"] == "linux" and not isinstance(record.get("boot"), str))):
            return "unknown"
        current = read_process_lifetime(record["pid"])
        return "alive" if current == record else "dead"
    except ProcessLookupError:
        return "dead"
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError):
        return "unknown"


def pid_state(pid):
    """Liveness only: alive/dead/unknown. Never grants permission to signal."""
    if type(pid) is not int or not 0 < pid <= 0xffffffff:
        return "unknown"
    try:
        if os.name == "nt":
            from ctypes import wintypes
            with _owned_windows_handle(pid) as (kernel, handle):
                return "alive" if _windows_handle_alive(kernel, handle) else "dead"
        os.kill(pid, 0)
        if Path("/proc").is_dir():
            fields = Path("/proc/{}/stat".format(pid)).read_text(errors="replace").rsplit(")", 1)[1].split()
            if fields[0] == "Z":
                return "dead"
        return "alive"
    except ProcessLookupError:
        return "dead"
    except FileNotFoundError:
        return "dead"
    except (OSError, ValueError, IndexError):
        return "unknown"


def read_owned_process(pid):
    if type(pid) is not int or pid <= 0:
        raise ValueError("Invalid process id")
    if os.name == "nt":
        with _owned_windows_handle(pid) as (kernel, handle):
            return _owned_windows_identity(kernel, handle, pid)
    if Path("/proc").is_dir():
        try:
            fields = Path("/proc/{}/stat".format(pid)).read_text(errors="replace").rsplit(")", 1)[1].split()
            if fields[0] == "Z":
                raise ProcessLookupError(pid)
            try:
                executable = os.readlink("/proc/{}/exe".format(pid))
            except PermissionError:
                # Another user namespace (bubblewrap, an FHS environment)
                # denies the exe link even to the same user. Boot id and
                # start ticks remain the identity; the path is unavailable,
                # and nothing that needs it may treat this record as a match.
                executable = None
        except FileNotFoundError:
            raise ProcessLookupError(pid) from None
        # Missing boot metadata is unavailable identity, not a dead process.
        boot = next(int(row.split()[1]) for row in Path("/proc/stat").read_text().splitlines()
                    if row.startswith("btime "))
        return {"pid": pid, "created_at": boot + int(fields[19]) / os.sysconf("SC_CLK_TCK"),
                "executable": executable, "linux_start_ticks": int(fields[19]),
                "linux_uid": Path('/proc/{}'.format(pid)).stat().st_uid,
                "linux_boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip()}
    result = subprocess.run(["ps", "-p", str(pid), "-o", "lstart=", "-o", "comm="],
                            capture_output=True, text=True, timeout=5,
                            env=dict(os.environ, LC_ALL="C", TZ="UTC"))
    line = result.stdout.strip()
    if not line:
        if result.returncode == 1:
            raise ProcessLookupError(pid)
        raise OSError("Process identity unavailable")
    started, executable = line[:24], line[24:].strip()
    if not os.path.isabs(executable):
        raise OSError("Absolute process executable unavailable")
    # Parse the forced-C result without consulting this interpreter's locale.
    _, month, day, clock, year = started.split()
    months = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')
    stamp = (int(year), months.index(month) + 1, int(day)) + tuple(map(int, clock.split(':'))) + (0, 0, 0)
    return {"pid": pid, "created_at": calendar.timegm(stamp),
            "executable": executable}


def capture_spawned_process(process):
    """Capture authority while Popen still owns the child handle/unreaped PID."""
    if os.name == 'nt':
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        return _owned_windows_identity(kernel, process._handle, process.pid)
    # Do not poll/wait first: a POSIX child cannot reuse its PID before reap.
    return read_owned_process(process.pid)


def adopt_spawned_process(spawned, reported_pid):
    """Accept only the captured spawn or its proven, still-owned direct child.

    Windows venv interpreters are launchers. A reported PID alone conveys no
    ownership: parentage, creation order and both identities must still match.
    """
    if not _valid_owned_record(spawned) or owned_process_state(spawned) != 'alive':
        return None
    if reported_pid == spawned['pid']:
        return spawned
    if type(reported_pid) is not int or reported_pid <= 0:
        return None
    try:
        child = read_owned_process(reported_pid)
        if os.name == 'nt':
            parent = next((row.get('parent_pid') for row in _windows_process_rows()
                           if row['pid'] == reported_pid), None)
        elif Path('/proc').is_dir():
            fields = Path('/proc/{}/stat'.format(reported_pid)).read_text().rsplit(')', 1)[1].split()
            parent = int(fields[1])
        else:
            parent = int(subprocess.check_output(['ps', '-p', str(reported_pid), '-o', 'ppid='],
                                                 text=True, timeout=5).strip())
        if (parent == spawned['pid'] and child['created_at'] >= spawned['created_at']
                and owned_process_state(spawned) == 'alive'
                and owned_process_state(child) == 'alive'):
            return child
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        pass
    return None


def owned_process_state(record):
    if not _valid_owned_record(record):
        return "unknown"
    try:
        if os.name != "nt" and "linux_start_ticks" in record and Path("/proc").is_dir():
            # Boot id + start ticks identify this process across exec and file
            # replacement. The executable path is diagnostic on Linux.
            try:
                fields = Path("/proc/{}/stat".format(record["pid"])).read_text(errors="replace").rsplit(")", 1)[1].split()
            except FileNotFoundError:
                return "dead"
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            if (fields[0] == "Z" or boot != record["linux_boot_id"]
                    or int(fields[19]) > record["linux_start_ticks"]):
                return "dead"
            return "alive" if int(fields[19]) == record["linux_start_ticks"] else "mismatch"
        return _owned_identity_state(record, read_owned_process(record["pid"]))
    except ProcessLookupError:
        return "dead"
    except (OSError, ValueError, KeyError):
        return "unknown"


def _valid_owned_record(record, *, persisted=False):
    if not isinstance(record, dict):
        return False
    if persisted:
        from pathlib import PurePosixPath, PureWindowsPath
        if set(record) - {'pid', 'created_at', 'executable', 'linux_start_ticks', 'linux_boot_id', 'linux_uid'}:
            return False
        executable = record.get('executable')
        if executable is None:
            if 'linux_start_ticks' not in record:
                return False
        elif (not isinstance(executable, str) or executable != executable.strip()
                or any(ord(c) < 32 or ord(c) == 127 for c in executable)
                or not (PurePosixPath(executable).is_absolute() or PureWindowsPath(executable).is_absolute())):
            return False
        # Records can be read on another host, but their own platform facts
        # must agree. A Linux identity cannot name a Windows executable.
        elif any(key.startswith('linux_') for key in record) and not PurePosixPath(executable).is_absolute():
            return False
    if type(record.get("pid")) is not int or not 0 < record["pid"] <= 0xffffffff:
        return False
    created = record.get("created_at")
    if type(created) not in (int, float) or created <= 0:
        return False
    try:
        if not math.isfinite(created):
            return False
    except OverflowError:
        return False  # Corrupt integer timestamps cannot prove process ownership.
    if record.get("executable") is None:
        # Only a Linux boot/start-ticks identity stands without its path.
        if "linux_start_ticks" not in record:
            return False
    elif not isinstance(record["executable"], str) or not record["executable"]:
        return False
    if 'linux_uid' in record and (type(record['linux_uid']) is not int or record['linux_uid'] < 0):
        return False
    if "linux_start_ticks" in record or "linux_boot_id" in record:
        return (type(record.get("linux_start_ticks")) is int and record["linux_start_ticks"] >= 0
                and isinstance(record.get("linux_boot_id"), str) and bool(record["linux_boot_id"]))
    return True


def _owned_identity_state(record, current):
    if not _valid_owned_record(record) or not _valid_owned_record(current):
        return "unknown"
    if current["pid"] != record["pid"]:
        return "mismatch"
    if "linux_start_ticks" in current or "linux_start_ticks" in record:
        # Legacy wall-clock-only Linux records cannot prove ownership after a
        # clock adjustment. Refuse rather than infer death or signal a process.
        if "linux_start_ticks" not in current or "linux_start_ticks" not in record:
            return "unknown"
        if current["linux_boot_id"] != record["linux_boot_id"]:
            return "dead"
        old, new = record["linux_start_ticks"], current["linux_start_ticks"]
        if new > old:
            return "dead"
        return "alive" if new == old else "mismatch"
    if current == record:
        return "alive"
    if current["created_at"] > record["created_at"]:
        return "dead"  # Never signal the successor.
    return "mismatch"


# Stop waits this long on the held handle for an exit already under way: a
# loaded host can take seconds between the image query failing and the
# handle becoming signaled, or between TerminateProcess and exit.
_STOP_EXIT_WAIT_MS = 5000


class SignalledExitUnconfirmed(object):
    """Falsy like False: a termination was sent, but its exit is unconfirmed."""
    signalled = True

    def __bool__(self):
        return False
    __nonzero__ = __bool__

    def __repr__(self):
        return "SignalledExitUnconfirmed()"


SIGNALLED_EXIT_UNCONFIRMED = SignalledExitUnconfirmed()


def terminate_owned_process(record):
    """Return confirmed exit only. A mismatched/unknown identity never receives a signal.

    An unconfirmed exit after a sent termination returns the falsy
    SIGNALLED_EXIT_UNCONFIRMED instead of False.
    """
    if not _valid_owned_record(record):
        return False
    pid = record["pid"]
    if os.name == "nt":
        try:
            with _owned_windows_handle(pid, terminate=True) as (kernel, handle):
                try:
                    current = _owned_windows_identity(kernel, handle, pid)
                except ProcessLookupError:
                    return True
                except OSError:
                    # During natural exit, the image query can stop working
                    # before the same process handle becomes signaled. Wait
                    # only here in stop, never in the ordinary identity census.
                    # Uncertain identity grants no authority to send a signal.
                    return _windows_handle_exited(kernel, handle, _STOP_EXIT_WAIT_MS)
                state = _owned_identity_state(record, current)
                if state == "dead":
                    return True
                if state != "alive":
                    return False
                from ctypes import wintypes
                kernel.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
                kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
                if not kernel.TerminateProcess(handle, 1):
                    # A natural exit after identity verification needs no
                    # signal. Never turn access denial on a live process into
                    # successful cleanup, or re-open a possibly reused PID.
                    return _windows_handle_exited(kernel, handle, _STOP_EXIT_WAIT_MS)
                if kernel.WaitForSingleObject(handle, _STOP_EXIT_WAIT_MS) == 0:
                    return True
                return SIGNALLED_EXIT_UNCONFIRMED
        except ProcessLookupError:
            return True
        except OSError:
            return False
    pidfd = None
    sent = False
    try:
        if hasattr(os, "pidfd_open"):
            pidfd = os.pidfd_open(pid)
        state = owned_process_state(record)
        if state == "dead":
            return True
        if state != "alive":
            return False
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if pidfd is not None and hasattr(signal, "pidfd_send_signal"):
                signal.pidfd_send_signal(pidfd, sig)
            elif owned_process_state(record) == "alive":
                os.kill(pid, sig)
            else:
                if owned_process_state(record) == "dead":
                    return True
                return SIGNALLED_EXIT_UNCONFIRMED if sent else False
            sent = True
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                if owned_process_state(record) == "dead":
                    return True
                time.sleep(.05)
        return SIGNALLED_EXIT_UNCONFIRMED
    except ProcessLookupError:
        return True
    except OSError:
        return SIGNALLED_EXIT_UNCONFIRMED if sent else False
    finally:
        if pidfd is not None:
            os.close(pidfd)
