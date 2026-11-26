"""Private desktop assignment preserves process ownership and handle isolation."""
import json
import os
from pathlib import Path
import sys

import pytest

from tools.native_differential.desktop import WindowsDesktop, current_desktop
from tools.native_differential.processes import ProcessLedger


@pytest.mark.skipif(os.name != 'nt', reason='Windows desktops')
def test_private_desktop_preserves_unicode_and_does_not_inherit_unlisted_file(tmp_path):
    import msvcrt
    sentinel = tmp_path/'must-not-inherit.txt'
    sentinel.write_text('owned handle sentinel')
    fd = os.open(sentinel, os.O_RDONLY)
    os.set_inheritable(fd, True)
    handle = msvcrt.get_osfhandle(fd)
    report, desktop_record = {}, {}
    before = current_desktop()
    desktop = WindowsDesktop(desktop_record)
    ledger = ProcessLedger(report)
    source = '''
import ctypes,json,os
from ctypes import wintypes
from tools.native_differential.desktop import current_desktop
kernel=ctypes.WinDLL('kernel32',use_last_error=True)
fn=kernel.GetFinalPathNameByHandleW
fn.argtypes=[wintypes.HANDLE,wintypes.LPWSTR,wintypes.DWORD,wintypes.DWORD]
fn.restype=wintypes.DWORD
buffer=ctypes.create_unicode_buffer(32768)
length=fn(HANDLE,buffer,len(buffer),0)
print(json.dumps(dict(desktop=current_desktop(), value=os.environ['OWNED_UNICODE_VALUE'],
                     inherited_path=buffer.value if length else None),ensure_ascii=True))
'''.replace('fn(HANDLE,', 'fn('+str(handle)+',')
    try:
        with desktop.creation():
            result = ledger.run([sys.executable, '-c', source], cwd=Path(__file__).parents[1],
                env=dict(os.environ, OWNED_UNICODE_VALUE='Đường 東京'), capture_output=True,
                text=True, encoding='utf-8', check=True, timeout=20)
        data = json.loads(result.stdout)
        assert data['desktop'] == desktop.name
        assert data['value'] == 'Đường 東京'
        assert not (data['inherited_path'] or '').endswith(sentinel.name)
    finally:
        try:
            report['cleanup'] = ledger.finish()
        finally:
            desktop.close()
            os.close(fd)
    assert report['cleanup']['owned_process_cleanup_verified']
    assert desktop_record['closed'] and current_desktop() == before
