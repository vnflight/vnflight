"""Private Windows desktops for native workers, without switching user input.

STARTUPINFO.lpDesktop must be explicit: inheriting an HDESK alone does not give
grandchildren the same default desktop. CPython does not expose lpDesktop, so
the process factory supplies it while preserving Popen's handle allowlist.
https://learn.microsoft.com/windows/win32/winstation/thread-connection-to-a-desktop
"""
from contextlib import contextmanager
from contextvars import ContextVar
import ctypes
from ctypes import wintypes as w
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid

sys.modules.setdefault('tools.native_differential.desktop' if __name__ == 'native_differential.desktop'
                       else 'native_differential.desktop', sys.modules[__name__])
_selected = ContextVar('native_worker_desktop', default=None)
_proxy_lock = threading.Lock()


class _Startup(ctypes.Structure):
    _fields_ = [('cb', w.DWORD), ('reserved', w.LPWSTR), ('desktop', w.LPWSTR), ('title', w.LPWSTR),
                *[(name, w.DWORD) for name in ('x', 'y', 'xsize', 'ysize', 'xchars', 'ychars', 'fill', 'flags')],
                ('show', w.WORD), ('reserved_size', w.WORD), ('reserved_ptr', ctypes.c_void_p),
                ('stdin', w.HANDLE), ('stdout', w.HANDLE), ('stderr', w.HANDLE)]


class _StartupEx(ctypes.Structure):
    _fields_ = [('startup', _Startup), ('attributes', ctypes.c_void_p)]


class _Process(ctypes.Structure):
    _fields_ = [('process', w.HANDLE), ('thread', w.HANDLE), ('pid', w.DWORD), ('tid', w.DWORD)]


def _require(value):
    if not value:
        raise ctypes.WinError(ctypes.get_last_error())
    return value


def _apis():
    if os.name != 'nt':
        raise NotImplementedError('Native desktop isolation requires Windows')
    user = ctypes.WinDLL('user32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    for api, name, args, result in [
        (user, 'GetThreadDesktop', [w.DWORD], w.HANDLE),
        (user, 'GetProcessWindowStation', [], w.HANDLE),
        (user, 'GetUserObjectInformationW', [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD)], w.BOOL),
        (user, 'CreateDesktopW', [w.LPCWSTR, w.LPCWSTR, ctypes.c_void_p, w.DWORD, w.DWORD, ctypes.c_void_p], w.HANDLE),
        (user, 'SetThreadDesktop', [w.HANDLE], w.BOOL),
        (user, 'CloseDesktop', [w.HANDLE], w.BOOL),
        (kernel, 'GetCurrentThreadId', [], w.DWORD),
        (kernel, 'InitializeProcThreadAttributeList', [ctypes.c_void_p, w.DWORD, w.DWORD, ctypes.POINTER(ctypes.c_size_t)], w.BOOL),
        (kernel, 'UpdateProcThreadAttribute', [ctypes.c_void_p, w.DWORD, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p], w.BOOL),
        (kernel, 'DeleteProcThreadAttributeList', [ctypes.c_void_p], None),
        (kernel, 'CreateProcessW', [w.LPCWSTR, w.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, w.BOOL, w.DWORD, ctypes.c_void_p, w.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(_Process)], w.BOOL),
    ]:
        fn = getattr(api, name)
        fn.argtypes, fn.restype = args, result
    return user, kernel


def _name(user, handle):
    needed = w.DWORD()
    user.GetUserObjectInformationW(handle, 2, None, 0, ctypes.byref(needed))
    if not needed.value:
        raise ctypes.WinError(ctypes.get_last_error())
    buffer = ctypes.create_unicode_buffer(needed.value // ctypes.sizeof(ctypes.c_wchar))
    _require(user.GetUserObjectInformationW(handle, 2, buffer, ctypes.sizeof(buffer), ctypes.byref(needed)))
    return buffer.value


def current_desktop():
    user, kernel = _apis()
    return _name(user, _require(user.GetThreadDesktop(kernel.GetCurrentThreadId())))


def _environment(mapping):
    if mapping is None:
        return None
    rows = []
    for key, value in sorted(mapping.items(), key=lambda item: item[0].upper()):
        if not isinstance(key, str) or not isinstance(value, str) or not key or '\0' in key + value or '=' in key[1:]:
            raise ValueError('Invalid native worker environment')
        rows.append(key + '=' + value)
    return ctypes.create_unicode_buffer('\0'.join(rows) + '\0\0')


def _create_process(desktop, application, command, process_security, thread_security,
                    inherit, flags, environment, cwd, startup):
    if process_security is not None or thread_security is not None:
        raise ValueError('Native worker process security must use defaults')
    _, kernel = _apis()
    info = _StartupEx()
    info.startup.cb = ctypes.sizeof(info)
    info.startup.desktop = desktop
    info.startup.flags, info.startup.show = startup.dwFlags, startup.wShowWindow
    info.startup.stdin, info.startup.stdout, info.startup.stderr = startup.hStdInput, startup.hStdOutput, startup.hStdError
    attributes = getattr(startup, 'lpAttributeList', None) or {}
    if set(attributes) - {'handle_list'}:
        raise ValueError('Unsupported native worker process attributes')
    handles = attributes.get('handle_list', [])
    if inherit and not handles:
        raise ValueError('Native worker handle inheritance needs an explicit allowlist')
    storage = None
    try:
        if handles:
            size = ctypes.c_size_t()
            kernel.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
            if not size.value:
                raise ctypes.WinError(ctypes.get_last_error())
            storage = ctypes.create_string_buffer(size.value)
            _require(kernel.InitializeProcThreadAttributeList(storage, 1, 0, ctypes.byref(size)))
            info.attributes = ctypes.cast(storage, ctypes.c_void_p)
            array = (w.HANDLE * len(handles))(*handles)
            _require(kernel.UpdateProcThreadAttribute(info.attributes, 0, 0x20002,
                array, ctypes.sizeof(array), None, None))
        env = _environment(environment)
        cmd = ctypes.create_unicode_buffer(command) if command is not None else None
        result = _Process()
        sys.audit('_winapi.CreateProcess', application, command, cwd)
        _require(kernel.CreateProcessW(application, cmd, None, None, inherit,
            flags | 0x00080000 | 0x00000400, env, cwd, ctypes.byref(info), ctypes.byref(result)))
        return result.process, result.thread, result.pid, result.tid
    finally:
        if info.attributes:
            kernel.DeleteProcThreadAttributeList(info.attributes)


class _WinApiProxy:
    def __init__(self, original): self.original = original
    def __getattr__(self, name): return getattr(self.original, name)
    def CreateProcess(self, *args):
        desktop = _selected.get()
        if desktop is None:
            return self.original.CreateProcess(*args)
        return _create_process(desktop, *args)


class WindowsDesktop:
    def __init__(self, record):
        self.user, self.kernel = _apis()
        self.original = _require(self.user.GetThreadDesktop(self.kernel.GetCurrentThreadId()))
        self.name = 'vnflight-native-' + uuid.uuid4().hex
        station = _name(self.user, _require(self.user.GetProcessWindowStation()))
        self.full_name = station + '\\' + self.name
        self.record = record
        self.record.update(name=self.name, window_station=station, closed=False,
                           parent_before=_name(self.user, self.original))
        self.handle = _require(self.user.CreateDesktopW(self.name, None, None, 0, 0x10000000, None))
        try:
            _require(self.user.SetThreadDesktop(self.original))
        except BaseException:
            self.user.CloseDesktop(self.handle)
            self.handle = None
            raise

    @contextmanager
    def creation(self):
        if self.handle is None:
            raise RuntimeError('Native desktop is closed')
        # Other threads continue through CPython's ordinary CreateProcess. The
        # context-local override applies only during this factory's spawn call.
        with _proxy_lock:
            if not isinstance(subprocess._winapi, _WinApiProxy):
                subprocess._winapi = _WinApiProxy(subprocess._winapi)
        token = _selected.set(self.full_name)
        try:
            yield
        finally:
            _selected.reset(token)

    def close(self):
        if self.handle is not None:
            _require(self.user.CloseDesktop(self.handle))
            self.handle = None
        self.record.update(closed=True, parent_after=current_desktop())
        if self.record['parent_after'] != self.record['parent_before']:
            raise RuntimeError('Native worker changed the coordinator desktop')


def verify_worker_desktop():
    expected = os.environ.get('VNFLIGHT_NATIVE_DESKTOP')
    proof = os.environ.get('VNFLIGHT_NATIVE_DESKTOP_PROOF')
    if not expected and not proof:
        return
    if not expected or not proof or current_desktop() != expected:
        raise RuntimeError('Native worker did not inherit its private desktop')
    path = Path(proof)
    temporary = path.with_suffix('.pending')
    temporary.write_text(json.dumps(dict(expected=expected, observed=current_desktop(), pid=os.getpid())), encoding='utf-8')
    os.replace(temporary, path)
    # Keep the actual interpreter alive until the coordinator captures its
    # identity and job membership. Windows venv python.exe is a launcher.
    from math import isfinite
    timeout = float(os.environ['VNFLIGHT_NATIVE_WORKER_TIMEOUT'])
    if not isfinite(timeout) or timeout <= 0:
        raise ValueError('Invalid native worker deadline')
    deadline = time.monotonic() + timeout
    accepted = path.with_suffix('.accepted')
    while not accepted.exists():
        if time.monotonic() >= deadline:
            raise RuntimeError('Coordinator did not verify the native worker identity')
        time.sleep(.02)
