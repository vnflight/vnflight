"""Windows gate containment, established before a payload can spawn children.

A job owns inherited descendants even after every intermediate process exits.
This is gate tooling only; it never attaches an existing unrelated process.
"""
import ctypes
from ctypes import wintypes
import os
import subprocess
import time

_BASE_POPEN = subprocess.Popen
_CREATE_SUSPENDED = 0x4


class _Limits(ctypes.Structure):
    _fields_ = [('process_time', ctypes.c_int64), ('job_time', ctypes.c_int64),
                ('flags', wintypes.DWORD), ('minimum', ctypes.c_size_t),
                ('maximum', ctypes.c_size_t), ('active', wintypes.DWORD),
                ('affinity', ctypes.c_size_t), ('priority', wintypes.DWORD),
                ('scheduling', wintypes.DWORD)]


class _IOCounters(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint64) for name in
                ('read_ops', 'write_ops', 'other_ops', 'read_bytes', 'write_bytes', 'other_bytes')]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [('basic', _Limits), ('io', _IOCounters),
                ('process_memory', ctypes.c_size_t), ('job_memory', ctypes.c_size_t),
                ('peak_process_memory', ctypes.c_size_t), ('peak_job_memory', ctypes.c_size_t)]


class _Accounting(ctypes.Structure):
    _fields_ = [(name, ctypes.c_int64) for name in
                ('user_time', 'kernel_time', 'period_user_time', 'period_kernel_time')] + [
                (name, wintypes.DWORD) for name in
                ('page_faults', 'total_processes', 'active_processes', 'terminated_processes')]


def _kernel():
    if os.name != 'nt':
        raise NotImplementedError('Native gate process containment requires Windows Job Objects')
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    for name, args, result in [
        ('CreateJobObjectW', [ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE),
        ('SetInformationJobObject', [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD], wintypes.BOOL),
        ('AssignProcessToJobObject', [wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
        ('IsProcessInJob', [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)], wintypes.BOOL),
        ('QueryInformationJobObject', [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p], wintypes.BOOL),
        ('TerminateJobObject', [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
        ('CloseHandle', [wintypes.HANDLE], wintypes.BOOL),
    ]:
        fn = getattr(api, name)
        fn.argtypes, fn.restype = args, result
    return api


def _require(ok):
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())


class WindowsJob:
    def __init__(self, report):
        self.api = _kernel()
        self.handle = self.api.CreateJobObjectW(None, None)
        _require(self.handle)
        self.record = report.setdefault('process_job', dict(schema=1, platform='windows',
            started=False, roots=[], terminated=False, closed=False))
        try:
            limits = _ExtendedLimits()
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, no breakaway.
            _require(self.api.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
        except BaseException:
            self.api.CloseHandle(self.handle)
            self.handle = None
            raise

    def popen(self, args, *, register, **kwargs):
        if self.handle is None:
            raise RuntimeError('Gate job is already closed')
        flags = kwargs.pop('creationflags', 0)
        if flags & (0x01000000 | _CREATE_SUSPENDED):
            raise ValueError('Gate payload cannot request breakaway or its own suspended lifecycle')
        child = _BASE_POPEN(args, creationflags=flags | _CREATE_SUSPENDED, **kwargs)
        try:
            _require(self.api.AssignProcessToJobObject(self.handle, int(child._handle)))
            self.record['started'] = True
            self.record.pop('verified_empty_at', None)
            self.record['roots'].append(dict(pid=child.pid, assigned_before_resume=True))
            register(child)
            # Popen closes the primary-thread handle. Resume through its retained
            # exact process handle; failure is fatal before any payload executes.
            resume = ctypes.WinDLL('ntdll').NtResumeProcess
            resume.argtypes, resume.restype = [wintypes.HANDLE], wintypes.LONG
            if resume(int(child._handle)) != 0:
                raise OSError('Unable to resume contained gate payload')
            return child
        except BaseException:
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=10)
            raise

    def proves_member(self, identity):
        """Bind job membership to the exact recorded process on one handle."""
        if self.handle is None:
            return False
        from vnflight.process_ownership import (
            _owned_windows_handle, _owned_windows_identity, _owned_identity_state)
        try:
            with _owned_windows_handle(identity['pid']) as (kernel, handle):
                current = _owned_windows_identity(kernel, handle, identity['pid'])
                if _owned_identity_state(identity, current) != 'alive':
                    return False
                member = wintypes.BOOL()
                _require(self.api.IsProcessInJob(handle, self.handle, ctypes.byref(member)))
                return bool(member.value)
        except OSError:
            return False  # Unavailable or already exited is not membership proof.

    def wait_empty(self, timeout=10):
        deadline = time.monotonic() + timeout
        while True:
            accounting = _Accounting()
            _require(self.api.QueryInformationJobObject(self.handle, 1, ctypes.byref(accounting),
                                                        ctypes.sizeof(accounting), None))
            self.record.update(total_processes=int(accounting.total_processes),
                               active_processes=int(accounting.active_processes))
            if accounting.total_processes:
                self.record['started'] = True
            if accounting.active_processes == 0:
                self.record['verified_empty_at'] = time.time()
                return
            if time.monotonic() >= deadline:
                raise TimeoutError('Contained gate processes did not exit')
            time.sleep(.02)

    def finish(self, timeout=10):
        if self.handle is None:
            if self.record.get('active_processes') != 0 or not self.record.get('verified_empty_at'):
                raise RuntimeError('Gate job closed without verified exit')
            return self.record
        primary_error = None
        try:
            _require(self.api.TerminateJobObject(self.handle, 1))
            self.record['terminated'] = True
            self.wait_empty(timeout)
        except BaseException as exc:
            primary_error = exc
            raise
        finally:
            try:
                _require(self.api.CloseHandle(self.handle))
            except OSError as exc:
                self.record['close_error'] = repr(exc)
                if primary_error is None:
                    raise
            else:
                self.handle = None
                self.record['closed'] = True
        return self.record
