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


def boot_started_at():
    """Approximate wall-clock seconds of this boot, or None. Never identity."""
    try:
        if os.name == 'nt':
            uptime = ctypes.WinDLL('kernel32').GetTickCount64
            uptime.restype = ctypes.c_ulonglong
            return time.time() - uptime() / 1000.0
        return float(next(row.split()[1] for row in Path('/proc/stat').read_text().splitlines()
                          if row.startswith('btime ')))
    except (OSError, StopIteration, ValueError):
        return None


# A process that is just starting or exiting can briefly deny its exe link.
_CENSUS_REREADS = 5
_CENSUS_REREAD_S = 0.02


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
            entries = Path('/proc').iterdir()
            for reread in range(_CENSUS_REREADS + 1):
                denied = []
                for entry in entries:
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
                        denied.append(entry)
                if not denied:
                    return 'dead'
                if reread < _CENSUS_REREADS:
                    time.sleep(_CENSUS_REREAD_S)
                entries = denied
            return 'unknown'
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return 'unknown'


_WIN32_OWNERSHIP_KERNEL = None


def _windows_ownership_kernel():
    """Return a cached kernel32 binding and Toolhelp entry structure on Windows."""
    global _WIN32_OWNERSHIP_KERNEL
    if _WIN32_OWNERSHIP_KERNEL is not None:
        return _WIN32_OWNERSHIP_KERNEL
    from ctypes import wintypes as w

    class Entry(ctypes.Structure):
        _fields_ = [
            ('dwSize', w.DWORD), ('cntUsage', w.DWORD), ('pid', w.DWORD),
            ('heap', ctypes.c_size_t), ('module', w.DWORD), ('threads', w.DWORD),
            ('parent', w.DWORD), ('priority', w.LONG), ('flags', w.DWORD),
            ('name', w.WCHAR * 260),
        ]

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = (w.DWORD, w.DWORD)
    kernel.CreateToolhelp32Snapshot.restype = w.HANDLE
    for name in ('Process32FirstW', 'Process32NextW'):
        fn = getattr(kernel, name)
        fn.argtypes, fn.restype = (w.HANDLE, ctypes.POINTER(Entry)), w.BOOL
    kernel.OpenProcess.argtypes = (w.DWORD, w.BOOL, w.DWORD)
    kernel.OpenProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = (w.HANDLE,)
    kernel.WaitForSingleObject.argtypes = (w.HANDLE, w.DWORD)
    kernel.WaitForSingleObject.restype = w.DWORD
    kernel.GetProcessTimes.argtypes = (w.HANDLE,) + (ctypes.POINTER(w.FILETIME),) * 4
    kernel.QueryFullProcessImageNameW.argtypes = (
        w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)
    )
    _WIN32_OWNERSHIP_KERNEL = (kernel, Entry)
    return _WIN32_OWNERSHIP_KERNEL


def _windows_toolhelp_entries():
    """Fast Unicode Toolhelp snapshot of (pid, parent_pid, name) without per-PID opens."""
    kernel, entry_cls = _windows_ownership_kernel()
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    if snapshot == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    rows = []
    try:
        entry = entry_cls()
        entry.dwSize = ctypes.sizeof(entry)
        more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            rows.append({'pid': int(entry.pid), 'parent_pid': int(entry.parent), 'name': entry.name})
            more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
        if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.CloseHandle(snapshot)
    return rows


def _windows_process_rows():
    """Unicode Toolhelp census; inaccessible identities remain unknown.

    https://learn.microsoft.com/windows/win32/api/tlhelp32/ns-tlhelp32-processentry32w
    """
    for item in _windows_toolhelp_entries():
        pid = item['pid']
        try:
            row = read_owned_process(pid)
        except ProcessLookupError:
            row = None
        except (OSError, ValueError):
            row = {'pid': pid}
        if row is not None:
            yield dict(row, name=item['name'], parent_pid=item['parent_pid'])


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


def _loopback_endpoint(address):
    """(ip_address, port) with an IPv4-mapped IPv6 address reduced to IPv4."""
    import ipaddress
    host, port = address[0], address[1]
    ip = ipaddress.ip_address(str(host).split('%', 1)[0])
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip, int(port)


class ConnectionNotListed(OSError):
    """The connection is not in the system's TCP table: its peer has closed it."""


def _windows_tcp_owner(client, server):
    """Owning PID of the client end, from the system TCP tables.

    https://learn.microsoft.com/windows/win32/api/iphlpapi/nf-iphlpapi-getextendedtcptable
    """
    import ipaddress
    import socket
    from ctypes import wintypes as w
    iphlpapi = ctypes.WinDLL('iphlpapi')
    iphlpapi.GetExtendedTcpTable.argtypes = (ctypes.c_void_p, ctypes.POINTER(w.DWORD), w.BOOL,
                                             w.ULONG, ctypes.c_int, w.ULONG)
    iphlpapi.GetExtendedTcpTable.restype = w.DWORD
    class Row4(ctypes.Structure):
        _fields_ = [('state', w.DWORD), ('local_addr', ctypes.c_ubyte * 4), ('local_port', w.DWORD),
                    ('remote_addr', ctypes.c_ubyte * 4), ('remote_port', w.DWORD), ('pid', w.DWORD)]
    class Row6(ctypes.Structure):
        _fields_ = [('local_addr', ctypes.c_ubyte * 16), ('local_scope', w.DWORD), ('local_port', w.DWORD),
                    ('remote_addr', ctypes.c_ubyte * 16), ('remote_scope', w.DWORD),
                    ('remote_port', w.DWORD), ('state', w.DWORD), ('pid', w.DWORD)]
    owners = set()
    # Only the client's own address family: an IPv4-mapped peer was reduced
    # to IPv4, and IPv4 connections are listed in the IPv4 table.
    families = ((socket.AF_INET, Row4),) if client[0].version == 4 else ((23, Row6),)  # 23: AF_INET6
    for family, row_type in families:
        size = w.DWORD(0)
        buffer = None
        for _ in range(4):  # The table can grow between the size query and the read.
            result = iphlpapi.GetExtendedTcpTable(buffer, ctypes.byref(size), False, family, 5, 0)
            if result == 0:
                break
            if result != 122:  # ERROR_INSUFFICIENT_BUFFER
                raise OSError('TCP connection table unavailable (error {})'.format(result))
            buffer = ctypes.create_string_buffer(size.value + 4096)
            size = w.DWORD(len(buffer))
        else:
            raise OSError('TCP connection table kept changing')
        if buffer is None:
            continue
        count = w.DWORD.from_buffer(buffer).value
        rows = ctypes.cast(ctypes.addressof(buffer) + ctypes.sizeof(w.DWORD), ctypes.POINTER(row_type))
        for index in range(count):
            row = rows[index]
            local = _loopback_endpoint((ipaddress.ip_address(bytes(row.local_addr)),
                                        socket.ntohs(row.local_port & 0xffff)))
            remote = _loopback_endpoint((ipaddress.ip_address(bytes(row.remote_addr)),
                                         socket.ntohs(row.remote_port & 0xffff)))
            if local == client and remote == server:
                owners.add(row.pid)
    # A closed connection lingering in TIME_WAIT is listed with process id 0.
    owners.discard(0)
    if not owners:
        raise ConnectionNotListed('Registering connection not found in the TCP table')
    if len(owners) != 1:
        raise OSError('Registering connection is listed more than once')
    return owners.pop()


def _linux_tcp_inode(client, server):
    """Socket inode of the client end, from this network namespace's tables."""
    import ipaddress
    import struct
    inodes = set()
    for name in ('tcp', 'tcp6'):
        try:
            lines = Path('/proc/net/' + name).read_text().splitlines()[1:]
        except FileNotFoundError:
            continue
        for line in lines:
            fields = line.split()
            endpoints = []
            for text in fields[1:3]:
                address, port = text.split(':')
                # The kernel prints each 32-bit word of the address as a
                # host-order integer: pack it back to the address bytes.
                raw = b''.join(struct.pack('=I', int(address[i:i + 8], 16))
                               for i in range(0, len(address), 8))
                endpoints.append(_loopback_endpoint((ipaddress.ip_address(raw), int(port, 16))))
            if endpoints[0] == client and endpoints[1] == server:
                inodes.add(int(fields[9]))
    inodes.discard(0)  # A closed socket lingering in the table has no inode.
    if not inodes:
        raise ConnectionNotListed('Registering connection not found in the TCP table')
    if len(inodes) != 1:
        raise OSError('Registering connection is listed more than once')
    return inodes.pop()


def tcp_connection_owned_by(pid, client, server):
    """True when ``pid`` holds the client end of this loopback connection.

    ``client`` is the peer address the server accepted and ``server`` the
    server's own socket address. The answer comes from the operating system,
    never from what the peer says. OSError means the owner cannot be
    determined (an unsupported platform, a denied lookup): callers must refuse.
    """
    if type(pid) is not int or pid <= 0:
        raise ValueError('Invalid process id')
    client, server = _loopback_endpoint(client), _loopback_endpoint(server)
    if os.name == 'nt':
        return _windows_tcp_owner(client, server) == pid
    if Path('/proc/net/tcp').exists():
        target = 'socket:[{}]'.format(_linux_tcp_inode(client, server))
        try:
            descriptors = os.listdir('/proc/{}/fd'.format(pid))
        except (FileNotFoundError, ProcessLookupError):
            raise OSError('The reported process has exited or its descriptors are hidden') from None
        for descriptor in descriptors:
            try:
                if os.readlink('/proc/{}/fd/{}'.format(pid, descriptor)) == target:
                    return True
            except (FileNotFoundError, ProcessLookupError):
                continue
        return False
    raise OSError('Connection ownership lookup is supported on Windows and Linux only')


def process_started_at(record):
    """Wall-clock seconds for diagnostics/registration bounds, never identity."""
    if not _valid_owned_record(record):
        raise ValueError('Invalid process identity')
    return record['created_at'] - (11644473600 if os.name == 'nt' else 0)


@contextmanager
def _owned_windows_handle(pid, terminate=False):
    kernel, _ = _windows_ownership_kernel()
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
    result = kernel.WaitForSingleObject(handle, timeout_ms)
    if result not in (0, 258):
        raise OSError('Process signal state unavailable')
    return result == 0


def _windows_handle_alive(kernel, handle):
    """An exited process can legitimately return STILL_ACTIVE (259)."""
    return not _windows_handle_exited(kernel, handle)


def _windows_creation_ticks(kernel, handle):
    from ctypes import wintypes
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


def _launcher_thread_states(pid):
    # A worker thread can fork even after the leader stops. A task name
    # can itself contain a closing parenthesis.
    return {(task / "stat").read_bytes().rsplit(b") ", 1)[-1][:1].decode("ascii")
            for task in Path("/proc/{}/task".format(pid)).iterdir()}


@contextmanager
def _pause_linux_launcher(record):
    """Stop a verified session leader from forking during the final census."""
    fd = None
    paused = False
    pid = record["pid"]
    try:
        try:
            if ("linux_start_ticks" in record and hasattr(os, "pidfd_open")
                    and hasattr(signal, "pidfd_send_signal") and pid != os.getpid()
                    and os.getsid(pid) == pid):
                fd = os.pidfd_open(pid)
                states = _launcher_thread_states(pid)
                if states and not states.intersection(("T", "t")) and owned_process_state(record) == "alive":
                    signal.pidfd_send_signal(fd, signal.SIGSTOP)
                    paused = True
                    deadline = time.monotonic() + 0.5
                    while _launcher_thread_states(pid) != {"T"} and time.monotonic() < deadline:
                        time.sleep(.01)
        except OSError:
            pass  # Older kernel, inaccessible tasks or already gone. Use the ordinary census.
        yield
    finally:
        if fd is not None:
            try:
                if paused:
                    # An interrupted stop must not leave the launcher frozen.
                    signal.pidfd_send_signal(fd, signal.SIGCONT)
            except OSError:
                pass  # Normally gone by now.
            finally:
                os.close(fd)


@contextmanager
def held_owned_process(record):
    """Keep a live owned process's PID its own, also after it exits.

    Yields True only while that holds: on Windows an open handle to the
    verified process keeps the system from reusing its PID, so a census
    taken after the process ended still reads its children by parentage
    (capture_launched_children with handle_held=True). POSIX has no such
    hold. On Linux pause it for the pre-exit census instead.
    """
    if not _valid_owned_record(record):
        yield False
        return
    if os.name != "nt":
        with _pause_linux_launcher(record):
            yield False
        return
    holder = _owned_windows_handle(record["pid"])
    try:
        kernel, handle = holder.__enter__()
    except OSError:  # Including ProcessLookupError: nothing left to hold.
        yield False
        return
    try:
        try:
            held = _owned_identity_state(record, _owned_windows_identity(kernel, handle, record["pid"])) == "alive"
        except OSError:
            held = False
        yield held
    finally:
        holder.__exit__(None, None, None)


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
        kernel, _ = _windows_ownership_kernel()
        return _owned_windows_identity(kernel, process._handle, process.pid)
    # Do not poll/wait first: a POSIX child cannot reuse its PID before reap.
    return read_owned_process(process.pid)


def _started_before(process, other):
    """Compare Linux start ticks of one boot; the wall clock can be corrected."""
    if (process.get('linux_boot_id') and process.get('linux_boot_id') == other.get('linux_boot_id')
            and 'linux_start_ticks' in process and 'linux_start_ticks' in other):
        return process['linux_start_ticks'] < other['linux_start_ticks']
    return process['created_at'] < other['created_at']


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
            parent = next((row.get('parent_pid') for row in _windows_toolhelp_entries()
                           if row['pid'] == reported_pid), None)
        elif Path('/proc').is_dir():
            fields = Path('/proc/{}/stat'.format(reported_pid)).read_text().rsplit(')', 1)[1].split()
            parent = int(fields[1])
        else:
            parent = int(subprocess.check_output(['ps', '-p', str(reported_pid), '-o', 'ppid='],
                                                 text=True, timeout=5).strip())
        if (parent == spawned['pid'] and not _started_before(child, spawned)
                and owned_process_state(spawned) == 'alive'
                and owned_process_state(child) == 'alive'):
            return child
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        pass
    return None


_MAX_LAUNCHED_CHILDREN = 32


def _linux_parent_rows():
    """(pid, parent pid, session id, start ticks) of every readable /proc row."""
    for entry in Path('/proc').iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fields = (entry / 'stat').read_text(errors='replace').rsplit(')', 1)[1].split()
            yield dict(pid=int(entry.name), parent_pid=int(fields[1]), session=int(fields[3]),
                       ticks=int(fields[19]))
        except (OSError, ValueError, IndexError):
            continue


def _launch_census_rows():
    """(taken, rows) for capture_launched_children, or None on another platform.

    Windows rows read parent linkage from the Toolhelp snapshot first and query
    native identity only for matching descendants: ``taken`` is recorded
    immediately before taking the snapshot, so any process created during or
    after snapshot enumeration that reuses a listed child's PID is rejected by
    ``created_at > taken``. Linux rows carry the session and the start ticks the
    identity read must match.
    """
    if os.name == 'nt':
        taken = time.time() + 11644473600
        return taken, _windows_toolhelp_entries()
    if Path('/proc').is_dir():
        return None, list(_linux_parent_rows())
    return None


def capture_launched_children(launcher, *, handle_held=True):
    """Exact identities of the processes a launcher started, proven by parentage.

    Call only while the caller still holds the launcher's spawn handle
    (Windows) or has not reaped it (POSIX): the launcher's PID then names no
    other process, so a process whose parent is that PID and that started
    after the launcher is its child, also once the launcher has exited (a
    Ren'Py 6.99 renpy.exe starts the engine and exits). On Linux an exited
    launcher's children are reparented, but they stay in its session: a
    session's id is its leader's PID, and only the process holding that PID
    can start one (POSIX launches start in a new session), so a process in
    that session that started after the launcher is the launch's own.
    A child's own children count while that child is alive after the census
    was read.
    Without the handle (handle_held=False: a stop in another process), the
    launcher's PID is its own only while it runs: it must still be alive
    after the census was read, which proves the PID named it for the whole
    time the census covers.
    A row whose identity cannot be read is left out. Nothing is matched by
    name or path, and the identities grant a signal only through
    terminate_owned_process's identity check.
    """
    if not _valid_owned_record(launcher):
        return []
    try:
        census = _launch_census_rows()
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    if census is None:
        return []
    taken, rows = census
    if not handle_held and owned_process_state(launcher) != 'alive':
        return []
    found, frontier, seen = [], [(launcher, True)], {launcher['pid']}
    while frontier and len(found) < _MAX_LAUNCHED_CHILDREN:
        parent, held = frontier.pop()
        # An unheld parent's PID is its own only while it is alive.
        if not held and owned_process_state(parent) != 'alive':
            continue
        for row in rows:
            member = row.get('parent_pid') == parent['pid'] or (held and row.get('session') == parent['pid'])
            if not member or row['pid'] in seen:
                continue
            identity = row.get('identity')
            if identity is None:
                try:
                    identity = read_owned_process(row['pid'])
                except (OSError, ValueError):
                    continue
                if 'ticks' in row and identity.get('linux_start_ticks') != row.get('ticks'):
                    continue  # Not the process the census listed under this parent.
            if (not _valid_owned_record(identity) or _started_before(identity, parent)
                    or (taken is not None and identity['created_at'] > taken)):
                continue
            seen.add(row['pid'])
            found.append(identity)
            frontier.append((identity, False))
            if len(found) >= _MAX_LAUNCHED_CHILDREN:
                break
    return found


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
            try:
                pidfd = os.pidfd_open(pid)
            except ProcessLookupError:
                raise
            except OSError:
                # Some kernels answer EINVAL for a PID already reaped. Without
                # a pidfd, the identity is checked again before each signal.
                pidfd = None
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
