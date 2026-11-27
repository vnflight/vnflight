#!/usr/bin/env python3
"""Generated vnflight entry point; keep _vnflight_runtime.py beside this file."""
import hashlib as _vnf_hashlib
import importlib.machinery as _vnf_machinery
import importlib.util as _vnf_util
from pathlib import Path as _vnf_Path
import sys as _vnf_sys

__version__ = "0.9.0"
_VNFLIGHT_RUNTIME_SHA256 = "59ee70acc6116a2daaf86806225b97c131cdb457703c3a8a22aa8c424d934ec2"


def _vnf_load_runtime():
    entry = _vnf_Path(__file__).resolve()
    path = entry.with_name("_vnflight_runtime.py")
    try:
        source = path.read_bytes()
    except OSError as exc:
        raise SystemExit("vnflight runtime is missing or unreadable; restore the matching "
                         "vnflight.py and _vnflight_runtime.py pair. " + str(exc))
    if _vnf_hashlib.sha256(source).hexdigest() != _VNFLIGHT_RUNTIME_SHA256:
        raise SystemExit("vnflight runtime does not match this entry point; restore both "
                         "vnflight.py and _vnflight_runtime.py from the same build.")
    # Timestamp caches can serve old code after a same-size edit within one
    # timestamp tick. Only a checked source-hash cache may execute this build.
    cache = _vnf_Path(_vnf_util.cache_from_source(str(path)))
    header = _vnf_util.MAGIC_NUMBER + b"\x03\x00\x00\x00" + _vnf_util.source_hash(source)
    try:
        with cache.open("rb") as stream:
            cached = stream.read(16) == header
    except OSError:
        cached = False
    if not cached and not _vnf_sys.dont_write_bytecode:
        import py_compile
        try:
            py_compile.compile(str(path), doraise=True,
                               invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
            cached = True
        except (OSError, py_compile.PyCompileError):
            pass  # Read-only release directories remain usable without a cache.
    class PinnedLoader(_vnf_machinery.SourceFileLoader):
        def get_data(self, filename):
            # Bind imports and hash-cache validation to the bytes checked
            # above, even if another build replaces the source concurrently.
            return source if filename == str(path) else super().get_data(filename)
    spec = _vnf_util.spec_from_file_location(
        "_vnflight_runtime", path, loader=PinnedLoader("_vnflight_runtime", str(path)))
    runtime = _vnf_util.module_from_spec(spec)
    runtime._VNFLIGHT_ENTRY_POINT = str(entry)
    _vnf_sys.modules[spec.name] = runtime
    if cached:
        try:
            code = spec.loader.get_code(spec.name)
        except (OSError, EOFError, ImportError, ValueError, SystemError):
            code = compile(source, str(path), "exec")
            if not _vnf_sys.dont_write_bytecode:
                import py_compile
                try:
                    py_compile.compile(str(path), doraise=True,
                                       invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
                except (OSError, py_compile.PyCompileError):
                    pass
    else:
        code = compile(source, str(path), "exec")
    exec(code, runtime.__dict__)
    return runtime


_vnf_runtime = _vnf_load_runtime()
# Keep runpy/import callers able to inspect the generated artifact's API.
globals().update({name: value for name, value in vars(_vnf_runtime).items()
                  if not name.startswith("__")})
if __name__ == "__main__":
    raise SystemExit(_vnf_runtime.main())
