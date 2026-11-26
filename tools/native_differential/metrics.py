"""Read-only host load observations; sampling never determines test outcomes."""
import ctypes
import os
import shutil
import struct
import time


class HostLoad:
    def __init__(self, output):
        self.output = output
        self.previous = None

    def sample(self):
        row = dict(at=time.time())
        try:
            row['output_free_bytes'] = shutil.disk_usage(self.output).free
            if os.name == 'nt':
                api = ctypes.WinDLL('kernel32', use_last_error=True)
                idle, kernel, user = (ctypes.c_ulonglong() for _ in range(3))
                if not api.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
                    raise ctypes.WinError(ctypes.get_last_error())
                current = (idle.value, kernel.value + user.value)
                if self.previous:
                    idle_delta = current[0] - self.previous[0]
                    total_delta = current[1] - self.previous[1]
                    if total_delta > 0:
                        row['cpu_percent'] = 100 * (1 - idle_delta / total_delta)
                self.previous = current
                memory = ctypes.create_string_buffer(64)
                struct.pack_into('I', memory, 0, 64)
                if not api.GlobalMemoryStatusEx(memory):
                    raise ctypes.WinError(ctypes.get_last_error())
                row['memory_percent'] = struct.unpack_from('I', memory, 4)[0]
                row['memory_total_bytes'], row['memory_free_bytes'] = struct.unpack_from('QQ', memory, 8)
        except Exception as exc:
            row['error'] = repr(exc)
        return row
