import os
import stat

from vnflight.lib import _write_launch_payload


def test_launch_file_is_private_before_and_after_shim_claim(tmp_path):
    from test_shim_static import _launch_file_namespace
    target = tmp_path / "vnflight_launch.json"
    path, error = _write_launch_payload(tmp_path, target, "http://127.0.0.1:8385",
                                      "secret", None, None, "launch")
    assert error is None and path
    assert_private(target)
    import json
    ns, _ = _launch_file_namespace(tmp_path)
    assert ns["_vnf_claim_launch_file"](json.loads(target.read_text()))
    assert_private(target)


def assert_private(path):
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        return
    import ctypes
    from ctypes import wintypes
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    size = wintypes.DWORD()
    api.GetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p,
                                     wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    api.GetFileSecurityW(str(path), 4, None, 0, ctypes.byref(size))
    buffer = ctypes.create_string_buffer(size.value)
    assert api.GetFileSecurityW(str(path), 4, buffer, size, ctypes.byref(size))
    control, revision = wintypes.WORD(), wintypes.DWORD()
    assert api.GetSecurityDescriptorControl(buffer, ctypes.byref(control), ctypes.byref(revision))
    assert control.value & 0x1000  # SE_DACL_PROTECTED: no shared-folder inheritance.
